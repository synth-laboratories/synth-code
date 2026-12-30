import AppKit
import CryptoKit
import Darwin
import IOSurface
import QuartzCore
import WebKit
import SwiftUI

// MARK: - Typed Visual Panel Model

enum VisualPanelKind: String, Codable, Equatable, CaseIterable, Sendable {
  case glyph
  case localApp = "local_app"
  case runeApp = "rune_app"
  case terminal

  var label: String {
    switch self {
    case .glyph: return "Glyph"
    case .localApp: return "Local App"
    case .runeApp: return "Rune App"
    case .terminal: return "Terminal"
    }
  }
}

enum VisualPanelVisibility: String, Codable, Equatable, Sendable {
  case visible
  case hiddenWarm = "hidden_warm"
  case minimized
}

struct EvidenceRef: Equatable, Sendable {
  let runId: String
  let targetPath: String
  let targetSha256: String

  init(runId: String, targetPath: String, targetSha256: String) {
    self.runId = runId
    self.targetPath = targetPath
    self.targetSha256 = targetSha256
  }

  func targetChanged(path: String, newSha256: String) -> Bool {
    targetPath == path && targetSha256 != newSha256
  }
}

struct VisualPanelDescriptor: Equatable, Sendable {
  let panelId: String
  var title: String
  var ownerRole: String
  var kind: VisualPanelKind
  var trust: VisualPanelTrust
  var evidence: EvidenceRef?
  var url: URL?
  var nonce: String?
  var inlineHTML: String?
  var terminalText: String?
  var shmPath: String?
  var preferredSize: CGSize
  var privateContent = false
  var requestedBounds: PanelBounds?
  var dataPanel: NativePanelContent?
  var evidenceView: EvidenceContent?

  init(
    panelId: String,
    title: String,
    ownerRole: String,
    kind: VisualPanelKind,
    trust: VisualPanelTrust = .compiledOnly,
    evidence: EvidenceRef? = nil,
    url: URL? = nil,
    nonce: String? = nil,
    inlineHTML: String? = nil,
    terminalText: String? = nil,
    shmPath: String? = nil,
    preferredSize: CGSize = CGSize(width: 520, height: 380)
  ) {
    self.panelId = panelId
    self.title = title
    self.ownerRole = ownerRole
    self.kind = kind
    self.trust = trust
    self.evidence = evidence
    self.url = url
    self.nonce = nonce
    self.inlineHTML = inlineHTML
    self.terminalText = terminalText
    self.shmPath = shmPath
    self.preferredSize = preferredSize
  }

  /// True when this descriptor renders via the offscreen `SurfaceFrameView` + `SPV1FrameReader`.
  /// Always true for `.runeApp`, and also true for `.glyph` when an `shmPath` stream is provided
  /// without a loopback `url` or explicit `inlineHTML`.
  var usesSPV1Surface: Bool {
    if kind == .runeApp { return true }
    guard kind == .glyph, url == nil, inlineHTML == nil else { return false }
    let trimmed = shmPath?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    return !trimmed.isEmpty
  }

  @discardableResult
  mutating func invalidateIfTargetChanged(path: String, newSha256: String) -> Bool {
    guard trust.isInvalidatedOnTargetChange,
      let evidence,
      evidence.targetChanged(path: path, newSha256: newSha256)
    else { return false }
    trust = .staleInvalidated
    return true
  }
}

struct VisualPanelState: Equatable, Sendable {
  var descriptor: VisualPanelDescriptor
  var visibility: VisualPanelVisibility = .hiddenWarm
  var docked: Bool = false
  var crashed: Bool = false
  var crashReason: String?
  var unreadActivity: Bool = false
  var revision: Int = 0

  @discardableResult
  mutating func invalidateIfTargetChanged(path: String, newSha256: String) -> Bool {
    guard descriptor.invalidateIfTargetChanged(path: path, newSha256: newSha256) else {
      return false
    }
    revision += 1
    return true
  }
}

struct VisualPanelContext: Equatable, Sendable {
  let panelId: String
  let title: String
  let targetPath: String?
  let targetSha256: String?
  let trust: VisualPanelTrust

  private static let credentialRedactionPatterns: [(NSRegularExpression, String)] = {
    let specs: [(String, String)] = [
      (#"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}"#, "Bearer [REDACTED]"),
      (#"(?i)://[^/\s:@]+:[^/\s@]+@"#, "://[REDACTED]@"),
      (#"(?i)\b(api[_-]?key|token|secret|password|passwd|nonce|authorization)\s*([=:])\s*[^\s&;,\"']+"#, "$1$2[REDACTED]"),
      (#"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,}|AIza[0-9A-Za-z_-]{16,}|AKIA[0-9A-Z]{16}|xox[bpas]-[A-Za-z0-9-]{10,})\b"#, "[REDACTED]"),
    ]
    return specs.compactMap { pattern, template in
      guard let regex = try? NSRegularExpression(pattern: pattern) else { return nil }
      return (regex, template)
    }
  }()

  /// Strips control characters and scrubs ambient credentials from local display strings.
  static func sanitizeField(_ raw: String, limit: Int) -> String {
    let scalars = raw.unicodeScalars.filter { $0.value >= 32 && $0.value != 127 }
    var cleaned = String(String.UnicodeScalarView(scalars))
      .trimmingCharacters(in: .whitespacesAndNewlines)
    for (regex, template) in credentialRedactionPatterns {
      let range = NSRange(cleaned.startIndex..<cleaned.endIndex, in: cleaned)
      cleaned = regex.stringByReplacingMatches(in: cleaned, range: range, withTemplate: template)
    }
    if cleaned.count <= limit { return cleaned }
    return String(cleaned.prefix(limit))
  }

  /// Minimal typed reference sent separately in `draft["panel"]`; the Python companion
  /// validates visibility, freshness, run, and digest before attaching canonical evidence.
  var reference: Object {
    var result: Object = ["panel_id": Self.sanitizeField(panelId, limit: 128)]
    if let targetSha256, !targetSha256.isEmpty {
      result["target_sha256"] = Self.sanitizeField(targetSha256, limit: 64)
    }
    return result
  }

}

// MARK: - Strict Loopback & Nonce Security Policy

enum VisualPanelURLPolicy {
  private static let allowedHosts: Set<String> = ["127.0.0.1", "localhost"]

  static func normalizedNonce(_ nonce: String?) -> String? {
    guard let raw = nonce else { return nil }
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty,
      trimmed.utf8.count <= 512,
      !trimmed.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) })
    else { return nil }
    return trimmed
  }

  /// Strictly permits only `http://127.0.0.1:<port>/...` or `http://localhost:<port>/...`
  /// with a valid port, no userinfo spoofing, and a non-empty per-panel bearer nonce.
  static func isValid(url: URL?, nonce: String?) -> Bool {
    guard normalizedNonce(nonce) != nil,
      let url,
      let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
      let scheme = components.scheme?.lowercased(),
      scheme == "http",
      components.user == nil,
      components.password == nil,
      let host = components.host?.lowercased(),
      allowedHosts.contains(host),
      let port = components.port,
      (1...65_535).contains(port)
    else { return false }
    return true
  }

  static func isAllowedNavigation(_ url: URL, allowedOrigin: URL?, nonce: String?) -> Bool {
    guard isValid(url: url, nonce: nonce) else { return false }
    guard let allowedOrigin, isValid(url: allowedOrigin, nonce: nonce) else { return false }
    guard let origin = URLComponents(url: allowedOrigin, resolvingAgainstBaseURL: false),
      let target = URLComponents(url: url, resolvingAgainstBaseURL: false)
    else { return false }
    return origin.host?.lowercased() == target.host?.lowercased() && origin.port == target.port
  }

  static func authorizedRequest(url: URL?, nonce: String?) -> URLRequest? {
    guard isValid(url: url, nonce: nonce),
      let url,
      let token = normalizedNonce(nonce)
    else { return nil }
    var request = URLRequest(url: url)
    request.cachePolicy = .reloadIgnoringLocalCacheData
    request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
    request.setValue(token, forHTTPHeaderField: "X-Synth-Panel-Nonce")
    return request
  }

  /// Wraps inline Glyph HTML/SVG with a strict zero-network, no-script Content-Security-Policy.
  static func sandboxedInlineHTML(_ body: String) -> String {
    let csp =
      "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; " +
      "base-uri 'none'; form-action 'none'; frame-src 'none'; object-src 'none'"
    return """
      <!doctype html>
      <html>
      <head>
      <meta charset="utf-8">
      <meta http-equiv="Content-Security-Policy" content="\(csp)">
      <style>
      html, body {
        margin: 0; padding: 14px 16px; background: transparent; color: #f7f7f8;
        font-family: -apple-system, BlinkMacSystemFont, sans-serif; font-size: 13px;
        line-height: 1.5; font-variant-numeric: tabular-nums;
        -webkit-font-smoothing: antialiased;
      }
      h3 { margin: 0 0 8px; font-size: 14px; font-weight: 600; letter-spacing: -0.015em; }
      p { margin: 0 0 10px; color: #d4d4d9; }
      ul { margin: 0; padding-left: 18px; }
      li { margin: 4px 0; }
      </style>
      </head>
      <body>\(body)</body>
      </html>
      """
  }
}

/// Only a physical button activation in the currently displayed document can
/// send a view intent. The page cannot access the isolated WebKit handler.
@MainActor
enum InlinePanelIntent {
  static let world = WKContentWorld.world(name: "SynthPanelControls")
  static let name = "panelControl"

  static func identity(_ panel: VisualPanelDescriptor) -> String? {
    guard panel.url == nil, panel.kind == .localApp || panel.kind == .glyph,
      let html = panel.inlineHTML, html.contains("data-synth-intent")
    else { return nil }
    let target = panel.evidence?.targetSha256 ?? ""
    let bytes = Data("\(panel.panelId)\0\(target)\0\(html)".utf8)
    return SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
  }

  static func detail(_ body: Any, panel: VisualPanelDescriptor) -> String? {
    guard panel.trust != .staleInvalidated,
      let fields = body as? [String: String], fields.count == 2,
      let revision = identity(panel), fields["revision"] == revision,
      let action = fields["action"], (1...48).contains(action.utf8.count),
      let first = action.utf8.first, (97...122).contains(first),
      action.utf8.allSatisfy({ (97...122).contains($0) || (48...57).contains($0) || $0 == 45 })
    else { return nil }
    return "content.\(revision).\(action)"
  }

  static func script(revision: String) -> WKUserScript {
    let source = """
      document.addEventListener('click', event => {
        if (!event.isTrusted || !(event.target instanceof Element)) return;
        const button = event.target.closest('button[data-synth-intent]:enabled');
        if (!button) return;
        const action = button.getAttribute('data-synth-intent');
        if (!/^[a-z][a-z0-9-]{0,47}$/.test(action)) return;
        event.preventDefault();
        window.webkit.messageHandlers.panelControl.postMessage({revision: '\(revision)', action});
      }, true);
      """
    return WKUserScript(
      source: source, injectionTime: .atDocumentEnd, forMainFrameOnly: true, in: world)
  }
}

// MARK: - Navigation Policy Delegate

@MainActor
final class VisualPanelNavigationGuard: NSObject, WKNavigationDelegate, WKScriptMessageHandler {
  var onControl: ((WKWebView, Any) -> Void)?
  var onEnded: ((WKWebView) -> Void)?

  func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { onEnded?(webView) }

  func userContentController(
    _ userContentController: WKUserContentController, didReceive message: WKScriptMessage
  ) {
    guard message.name == InlinePanelIntent.name, message.frameInfo.isMainFrame,
      allowInlineAboutBlank, let web = message.webView, web.url?.absoluteString == "about:blank",
      !web.isLoading
    else { return }
    onControl?(web, message.body)
  }

  var allowedOrigin: URL?
  var nonce: String?
  var allowInlineAboutBlank = false
  private(set) var lastBlockedURL: URL?

  func shouldAllow(url: URL?, navigationType: WKNavigationType) -> Bool {
    guard let url else { return false }
    if allowInlineAboutBlank && url.absoluteString == "about:blank" && navigationType == .other {
      return true
    }
    let allowed = VisualPanelURLPolicy.isAllowedNavigation(
      url, allowedOrigin: allowedOrigin, nonce: nonce)
    if !allowed { lastBlockedURL = url }
    return allowed
  }

  func webView(
    _ webView: WKWebView,
    decidePolicyFor navigationAction: WKNavigationAction,
    decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void
  ) {
    let allowed = shouldAllow(
      url: navigationAction.request.url, navigationType: navigationAction.navigationType)
    decisionHandler(allowed ? .allow : .cancel)
  }
}

// MARK: - Live SPV1 Double-Buffered BGRA Frame Reader

/// 24-byte little-endian `panel-surface.v1` SHM header (`<4sIIIII`):
/// `magic("SPV1")`, `width`, `height`, `stride`, `seq`, `flags`.
struct SPV1Header: Equatable, Sendable {
  static let magic: [UInt8] = [0x53, 0x50, 0x56, 0x31]  // "SPV1"
  static let byteCount: Int = 24
  static let flagReady: UInt32 = 0x1
  static let flagDoubleBuffered: UInt32 = 0x2
  static let flagActiveBack: UInt32 = 0x4

  let width: UInt32
  let height: UInt32
  let stride: UInt32
  let seq: UInt32
  let flags: UInt32

  var isReady: Bool { (flags & Self.flagReady) != 0 }
  var isDoubleBuffered: Bool { (flags & Self.flagDoubleBuffered) != 0 }
  var activeSlot: Int {
    (isDoubleBuffered && (flags & Self.flagActiveBack) != 0) ? 1 : 0
  }

  func encode() -> Data {
    var out = Data(capacity: Self.byteCount)
    out.append(contentsOf: Self.magic)
    for field in [width, height, stride, seq, flags] {
      var le = field.littleEndian
      withUnsafeBytes(of: &le) { out.append(contentsOf: $0) }
    }
    return out
  }

  static func decode(from pointer: UnsafeRawPointer, count: Int) throws -> SPV1Header {
    guard count >= Self.byteCount else {
      throw SPV1ReadError.fileTooSmall(count)
    }
    let bytes = UnsafeRawBufferPointer(start: pointer, count: Self.byteCount)
    guard bytes[0] == Self.magic[0],
      bytes[1] == Self.magic[1],
      bytes[2] == Self.magic[2],
      bytes[3] == Self.magic[3]
    else {
      throw SPV1ReadError.invalidMagic
    }
    func readUInt32LE(_ offset: Int) -> UInt32 {
      let b0 = UInt32(bytes[offset])
      let b1 = UInt32(bytes[offset + 1]) << 8
      let b2 = UInt32(bytes[offset + 2]) << 16
      let b3 = UInt32(bytes[offset + 3]) << 24
      return b0 | b1 | b2 | b3
    }
    return SPV1Header(
      width: readUInt32LE(4),
      height: readUInt32LE(8),
      stride: readUInt32LE(12),
      seq: readUInt32LE(16),
      flags: readUInt32LE(20))
  }

  static func decode(_ data: Data) throws -> SPV1Header {
    try data.withUnsafeBytes { raw in
      guard let base = raw.baseAddress else { throw SPV1ReadError.fileTooSmall(0) }
      return try decode(from: base, count: raw.count)
    }
  }
}

enum SPV1ReadError: Error, Equatable, Sendable {
  case invalidPath
  case symlinkNotAllowed
  case notRegularFile
  case fileTooSmall(Int)
  case fileTooLarge(actual: Int, limit: Int)
  case invalidMagic
  case notReady
  case invalidDimensions(width: UInt32, height: UInt32, stride: UInt32)
  case truncatedFrame(required: Int, actual: Int)
  case ioError(Int32)
  case concurrentModification
  case imageDecodeFailed
}

struct SPV1DecodedFrame {
  let header: SPV1Header
  let bgra: Data
  let image: CGImage
}

/// Reads double-buffered BGRA frames from a `0o600` `panel-surface.v1` SHM file without following
/// symlinks. Tracks the last decoded sequence number so unchanged frames incur zero pixel copies
/// and zero `CGImage` allocations.
final class SPV1FrameReader {
  static let defaultMaxBytes: Int = 64 * 1024 * 1024
  static let defaultMaxDimension: UInt32 = 8192
  private static let maxConsistencyAttempts: Int = 4

  let path: String
  let maxBytes: Int
  let maxDimension: UInt32
  private(set) var lastSeq: UInt32?
  private(set) var lastFlags: UInt32?
  private(set) var lastWidth: UInt32?
  private(set) var lastHeight: UInt32?

  init(
    path: String,
    maxBytes: Int = SPV1FrameReader.defaultMaxBytes,
    maxDimension: UInt32 = SPV1FrameReader.defaultMaxDimension
  ) {
    self.path = path
    self.maxBytes = max(SPV1Header.byteCount, maxBytes)
    self.maxDimension = max(1, maxDimension)
  }

  func reset() {
    lastSeq = nil
    lastFlags = nil
    lastWidth = nil
    lastHeight = nil
  }

  /// Reads and decodes the active BGRA buffer only when `seq` (or header metadata) has advanced.
  /// Returns `nil` if the frame has not changed since the last successful decode.
  func readNextFrame() throws -> SPV1DecodedFrame? {
    try readFrameInternal(skipIfUnchanged: true)
  }

  /// Reads and decodes the current active BGRA buffer unconditionally.
  static func readFrame(
    at path: String,
    maxBytes: Int = SPV1FrameReader.defaultMaxBytes,
    maxDimension: UInt32 = SPV1FrameReader.defaultMaxDimension
  ) throws -> SPV1DecodedFrame {
    let reader = SPV1FrameReader(path: path, maxBytes: maxBytes, maxDimension: maxDimension)
    guard let frame = try reader.readFrameInternal(skipIfUnchanged: false) else {
      throw SPV1ReadError.imageDecodeFailed
    }
    return frame
  }

  private func readFrameInternal(skipIfUnchanged: Bool) throws -> SPV1DecodedFrame? {
    guard !path.isEmpty, !path.utf8.contains(0) else {
      throw SPV1ReadError.invalidPath
    }
    var linkStat = Darwin.stat()
    let lstatCode = path.withCString { Darwin.lstat($0, &linkStat) }
    guard lstatCode == 0 else {
      throw SPV1ReadError.ioError(errno)
    }
    let fileType = linkStat.st_mode & S_IFMT
    if fileType == S_IFLNK {
      throw SPV1ReadError.symlinkNotAllowed
    }
    guard fileType == S_IFREG else {
      throw SPV1ReadError.notRegularFile
    }
    guard linkStat.st_uid == Darwin.getuid(), (linkStat.st_mode & 0o077) == 0 else {
      throw SPV1ReadError.ioError(EACCES)
    }
    guard linkStat.st_size >= Int64(SPV1Header.byteCount) else {
      throw SPV1ReadError.fileTooSmall(Int(max(0, linkStat.st_size)))
    }
    guard linkStat.st_size <= Int64(maxBytes) else {
      throw SPV1ReadError.fileTooLarge(actual: Int(min(linkStat.st_size, Int64(Int.max))), limit: maxBytes)
    }

    let fd = path.withCString { Darwin.open($0, O_RDONLY | O_NOFOLLOW) }
    guard fd >= 0 else {
      if errno == ELOOP { throw SPV1ReadError.symlinkNotAllowed }
      throw SPV1ReadError.ioError(errno)
    }
    defer { _ = Darwin.close(fd) }

    var openStat = Darwin.stat()
    guard Darwin.fstat(fd, &openStat) == 0 else {
      throw SPV1ReadError.ioError(errno)
    }
    guard (openStat.st_mode & S_IFMT) == S_IFREG else {
      throw SPV1ReadError.notRegularFile
    }
    guard openStat.st_uid == Darwin.getuid(), (openStat.st_mode & 0o077) == 0 else {
      throw SPV1ReadError.ioError(EACCES)
    }
    guard openStat.st_size >= Int64(SPV1Header.byteCount) else {
      throw SPV1ReadError.fileTooSmall(Int(max(0, openStat.st_size)))
    }
    guard openStat.st_size <= Int64(maxBytes) else {
      throw SPV1ReadError.fileTooLarge(actual: Int(min(openStat.st_size, Int64(Int.max))), limit: maxBytes)
    }
    let mappedSize = Int(openStat.st_size)

    let mapped = Darwin.mmap(nil, mappedSize, PROT_READ, MAP_SHARED, fd, 0)
    let mapFailed = UnsafeMutableRawPointer(bitPattern: -1)!
    guard mapped != mapFailed, let basePtr = mapped else {
      throw SPV1ReadError.ioError(errno)
    }
    defer { _ = Darwin.munmap(basePtr, mappedSize) }

    for _ in 0..<Self.maxConsistencyAttempts {
      let headerBefore = try SPV1Header.decode(from: basePtr, count: mappedSize)
      guard headerBefore.isReady else {
        throw SPV1ReadError.notReady
      }
      if skipIfUnchanged,
        lastSeq == headerBefore.seq,
        lastFlags == headerBefore.flags,
        lastWidth == headerBefore.width,
        lastHeight == headerBefore.height
      {
        return nil
      }

      guard headerBefore.width > 0,
        headerBefore.height > 0,
        headerBefore.width <= maxDimension,
        headerBefore.height <= maxDimension
      else {
        throw SPV1ReadError.invalidDimensions(
          width: headerBefore.width, height: headerBefore.height, stride: headerBefore.stride)
      }
      let (minStride, strideOverflow) = headerBefore.width.multipliedReportingOverflow(by: 4)
      guard !strideOverflow, headerBefore.stride >= minStride else {
        throw SPV1ReadError.invalidDimensions(
          width: headerBefore.width, height: headerBefore.height, stride: headerBefore.stride)
      }
      let strideInt = Int(headerBefore.stride)
      let heightInt = Int(headerBefore.height)
      let (frameSize, frameOverflow) = strideInt.multipliedReportingOverflow(by: heightInt)
      guard !frameOverflow, frameSize > 0, frameSize <= maxBytes else {
        throw SPV1ReadError.invalidDimensions(
          width: headerBefore.width, height: headerBefore.height, stride: headerBefore.stride)
      }

      let slot = headerBefore.activeSlot
      let (slotBytes, slotOverflow) = slot.multipliedReportingOverflow(by: frameSize)
      guard !slotOverflow else {
        throw SPV1ReadError.invalidDimensions(
          width: headerBefore.width, height: headerBefore.height, stride: headerBefore.stride)
      }
      let (pixelOffset, offsetOverflow) = SPV1Header.byteCount.addingReportingOverflow(slotBytes)
      let (pixelEnd, endOverflow) = pixelOffset.addingReportingOverflow(frameSize)
      guard !offsetOverflow, !endOverflow, pixelEnd <= mappedSize else {
        throw SPV1ReadError.truncatedFrame(
          required: endOverflow ? Int.max : pixelEnd, actual: mappedSize)
      }

      let pixels = Data(bytes: basePtr.advanced(by: pixelOffset), count: frameSize)
      let headerAfter = try SPV1Header.decode(from: basePtr, count: mappedSize)
      if headerAfter == headerBefore {
        guard
          let image = Self.makeBGRAImage(
            bytes: pixels,
            width: Int(headerBefore.width),
            height: heightInt,
            bytesPerRow: strideInt)
        else {
          throw SPV1ReadError.imageDecodeFailed
        }
        lastSeq = headerBefore.seq
        lastFlags = headerBefore.flags
        lastWidth = headerBefore.width
        lastHeight = headerBefore.height
        return SPV1DecodedFrame(header: headerBefore, bgra: pixels, image: image)
      }
    }

    throw SPV1ReadError.concurrentModification
  }

  private static func makeBGRAImage(
    bytes: Data, width: Int, height: Int, bytesPerRow: Int
  ) -> CGImage? {
    guard width > 0, height > 0, bytesPerRow >= width * 4, bytes.count >= bytesPerRow * height
    else { return nil }
    guard let provider = CGDataProvider(data: bytes as CFData) else { return nil }
    let bitmapInfo = CGBitmapInfo(
      rawValue: CGBitmapInfo.byteOrder32Little.rawValue
        | CGImageAlphaInfo.premultipliedFirst.rawValue)
    return CGImage(
      width: width,
      height: height,
      bitsPerComponent: 8,
      bitsPerPixel: 32,
      bytesPerRow: bytesPerRow,
      space: CGColorSpaceCreateDeviceRGB(),
      bitmapInfo: bitmapInfo,
      provider: provider,
      decode: nil,
      shouldInterpolate: true,
      intent: .defaultIntent)
  }
}

/// Reads `SPV1` frames on one serial background queue and hands only the finished image to the main
/// thread. While a read is running or its image is not yet drawn, further ticks are dropped; the next
/// read always takes the newest frame.
final class SurfaceFrameFetcher: @unchecked Sendable {
  struct Delivery: @unchecked Sendable { let image: CGImage }

  let path: String
  private let reader: SPV1FrameReader
  private let queue = DispatchQueue(label: "sideangel.panel.surface-frames", qos: .userInteractive)
  private let lock = NSLock()
  private var inFlight = false

  init(path: String) {
    self.path = path
    reader = SPV1FrameReader(path: path)
  }

  var lastSeq: UInt32? { queue.sync { reader.lastSeq } }

  func reset() { queue.sync { reader.reset() } }

  /// Reads once and waits for the result; for one-shot reads such as screenshots, never per tick.
  func readNow() -> CGImage? {
    queue.sync { (try? reader.readNextFrame())?.image }
  }

  /// Starts one background read unless the previous one is still running or undrawn. Returns false when dropped.
  @discardableResult
  func fetch(deliver: @escaping @MainActor @Sendable (Delivery) -> Void) -> Bool {
    guard claim() else { return false }
    queue.async { [self] in
      guard let image = (try? reader.readNextFrame())?.image else {
        release()
        return
      }
      let delivery = Delivery(image: image)
      DispatchQueue.main.async { [self] in
        MainActor.assumeIsolated { deliver(delivery) }
        release()
      }
    }
    return true
  }

  private func claim() -> Bool {
    lock.lock()
    defer { lock.unlock() }
    guard !inFlight else { return false }
    inFlight = true
    return true
  }

  private func release() {
    lock.lock()
    inFlight = false
    lock.unlock()
  }
}

private final class VisualPanelPollTimer {
  private var timer: DispatchSourceTimer?

  var isActive: Bool { timer != nil }

  func start(interval: TimeInterval, handler: @escaping @MainActor @Sendable () -> Void) {
    stop()
    let clampedMs = max(16, Int((interval * 1000.0).rounded()))
    let source = DispatchSource.makeTimerSource(queue: .main)
    source.schedule(
      deadline: .now() + .milliseconds(clampedMs),
      repeating: .milliseconds(clampedMs),
      leeway: .milliseconds(8))
    source.setEventHandler {
      MainActor.assumeIsolated {
        handler()
      }
    }
    timer = source
    source.resume()
  }

  func stop() {
    timer?.cancel()
    timer = nil
  }

  deinit {
    timer?.cancel()
  }
}

// MARK: - Offscreen Surface Host (Rune App)

@MainActor
final class SurfaceFrameView: NSView {
  private let surfaceLayer = CALayer()
  private let emptyLabel = label("Waiting for surface frame…", secondary: true)
  private var currentCGImage: CGImage?
  private(set) var frameCount = 0
  private(set) var hasFrame = false

  override var isFlipped: Bool { true }

  override init(frame frameRect: NSRect) {
    super.init(frame: frameRect)
    wantsLayer = true
    layer?.backgroundColor = Ink.color(0x141519, 0.78).cgColor
    surfaceLayer.contentsGravity = .resizeAspect
    surfaceLayer.masksToBounds = true
    layer?.addSublayer(surfaceLayer)
    emptyLabel.alignment = .center
    emptyLabel.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
    emptyLabel.textColor = Ink.muted
    addSubview(emptyLabel)
  }

  required init?(coder: NSCoder) { nil }

  override func layout() {
    super.layout()
    CATransaction.begin()
    CATransaction.setDisableActions(true)
    surfaceLayer.frame = bounds
    CATransaction.commit()
    emptyLabel.frame = NSRect(x: 16, y: max(12, bounds.midY - 10), width: max(0, bounds.width - 32), height: 20)
  }

  func updateFrame(cgImage: CGImage) {
    currentCGImage = cgImage
    CATransaction.begin()
    CATransaction.setDisableActions(true)
    surfaceLayer.contents = cgImage
    CATransaction.commit()
    frameCount += 1
    hasFrame = true
    emptyLabel.isHidden = true
    needsDisplay = true
  }

  func updateFrame(ioSurface: IOSurface) {
    currentCGImage = nil
    CATransaction.begin()
    CATransaction.setDisableActions(true)
    surfaceLayer.contents = ioSurface
    CATransaction.commit()
    frameCount += 1
    hasFrame = true
    emptyLabel.isHidden = true
    needsDisplay = true
  }

  override func draw(_ dirtyRect: NSRect) {
    Ink.color(0x141519, 0.78).setFill()
    dirtyRect.fill()
    guard let image = currentCGImage,
      image.width > 0, image.height > 0,
      bounds.width > 0, bounds.height > 0,
      let ctx = NSGraphicsContext.current?.cgContext
    else { return }
    let imgW = CGFloat(image.width)
    let imgH = CGFloat(image.height)
    let scale = min(bounds.width / imgW, bounds.height / imgH)
    let drawW = imgW * scale
    let drawH = imgH * scale
    let dest = CGRect(
      x: (bounds.width - drawW) / 2,
      y: (bounds.height - drawH) / 2,
      width: drawW,
      height: drawH)
    ctx.saveGState()
    ctx.translateBy(x: 0, y: bounds.height)
    ctx.scaleBy(x: 1, y: -1)
    let flippedDest = CGRect(
      x: dest.minX,
      y: bounds.height - dest.maxY,
      width: dest.width,
      height: dest.height)
    ctx.draw(image, in: flippedDest)
    ctx.restoreGState()
  }

  @discardableResult
  func updateBGRA(bytes: Data, width: Int, height: Int, bytesPerRow: Int) -> Bool {
    guard width > 0, height > 0, bytesPerRow >= width * 4, bytes.count >= bytesPerRow * height
    else { return false }
    guard let provider = CGDataProvider(data: bytes as CFData) else { return false }
    let bitmapInfo = CGBitmapInfo(
      rawValue: CGBitmapInfo.byteOrder32Little.rawValue
        | CGImageAlphaInfo.premultipliedFirst.rawValue)
    guard
      let image = CGImage(
        width: width,
        height: height,
        bitsPerComponent: 8,
        bitsPerPixel: 32,
        bytesPerRow: bytesPerRow,
        space: CGColorSpaceCreateDeviceRGB(),
        bitmapInfo: bitmapInfo,
        provider: provider,
        decode: nil,
        shouldInterpolate: true,
        intent: .defaultIntent)
    else { return false }
    updateFrame(cgImage: image)
    return true
  }

  func clearSurface() {
    currentCGImage = nil
    CATransaction.begin()
    CATransaction.setDisableActions(true)
    surfaceLayer.contents = nil
    CATransaction.commit()
    hasFrame = false
    emptyLabel.isHidden = false
    needsDisplay = true
  }
}

// MARK: - Crash-Isolated Overlay Banner

/// Says that a panel stopped, over what it last showed, with the one way on. What ended it is in the tooltip.
@MainActor
final class CrashOverlayBanner: NSView {
  static let height: CGFloat = 44
  static let words = "This panel stopped unexpectedly"
  private let mark = NSImageView()
  let heading = label(CrashOverlayBanner.words)
  let restartButton: Button

  override var isFlipped: Bool { true }
  override var wantsUpdateLayer: Bool { true }

  init(onRestart: @escaping () -> Void) {
    restartButton = Button("Restart", onRestart)
    super.init(frame: .zero)
    wantsLayer = true
    layer?.cornerRadius = 10
    layer?.cornerCurve = .continuous
    layer?.borderWidth = 1
    layer?.shadowColor = NSColor.black.cgColor
    layer?.shadowOpacity = 0.14
    layer?.shadowRadius = 8
    layer?.shadowOffset = CGSize(width: 0, height: -2)
    mark.image = NSImage(systemSymbolName: "exclamationmark.triangle", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 13, weight: .semibold))
    mark.contentTintColor = StateTone.err.color
    heading.font = .monospacedDigitSystemFont(ofSize: 13, weight: .medium)
    heading.textColor = WorkspaceType.body
    heading.lineBreakMode = .byTruncatingTail
    restartButton.controlSize = .regular
    restartButton.font = .systemFont(ofSize: 13, weight: .medium)
    for view in [mark, heading, restartButton] { addSubview(view) }
    isHidden = true
  }

  required init?(coder: NSCoder) { nil }

  override func updateLayer() {
    layer?.backgroundColor = NSColor.textBackgroundColor.cgColor
    layer?.borderColor = StateTone.err.color.withAlphaComponent(0.42).cgColor
  }

  func show(reason: String) {
    toolTip = reason
    heading.toolTip = reason
    isHidden = false
    needsLayout = true
  }

  func dismiss() {
    isHidden = true
    toolTip = nil
    heading.toolTip = nil
  }

  override func layout() {
    super.layout()
    let pad: CGFloat = 12, button = ceil(restartButton.intrinsicContentSize.width)
    mark.frame = NSRect(x: pad, y: (bounds.height - 16) / 2, width: 16, height: 16)
    restartButton.frame = NSRect(x: bounds.width - pad - button, y: (bounds.height - 24) / 2, width: button, height: 24)
    let start = mark.frame.maxX + 8
    heading.frame = NSRect(
      x: start, y: (bounds.height - 17) / 2, width: max(0, restartButton.frame.minX - 8 - start), height: 17)
  }
}

// MARK: - Visual Panel Window

@MainActor
private final class PanelGrip: NSView {
  var draggable = true
  var toggleSize: (() -> Void)?
  var didDrag: (() -> Void)?
  override var isFlipped: Bool { true }
  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

  override func hitTest(_ point: NSPoint) -> NSView? {
    let hit = super.hitTest(point)
    return hit is NSTextField ? self : hit
  }

  override func mouseDown(with event: NSEvent) {
    guard draggable else { return }
    if event.clickCount == 2 {
      toggleSize?()
    } else {
      let start = window?.frame
      window?.performDrag(with: event)
      if window?.frame != start { didDrag?() }
    }
  }
}

@MainActor
private final class PanelResizeGrip: NSView {
  var onPaper = false {
    didSet { if oldValue != onPaper { needsDisplay = true } }
  }

  var begin: (() -> PanelLayout?)?
  var resize: ((PanelLayout, NSPoint) -> Void)?
  private var drag: (start: NSPoint, layout: PanelLayout)?
  var dragging: Bool { drag != nil }

  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
  override var mouseDownCanMoveWindow: Bool { false }

  override func resetCursorRects() {
    super.resetCursorRects()
    addCursorRect(bounds, cursor: .frameResize(position: .bottomRight, directions: .all))
  }

  override func draw(_ dirtyRect: NSRect) {
    let mark = NSBezierPath()
    mark.lineWidth = onPaper ? 1.3 : 1.7
    mark.lineCapStyle = .round
    for i in [0, 5] {
      mark.move(to: NSPoint(x: 7 + i, y: 9))
      mark.line(to: NSPoint(x: 19, y: 21 - i))
    }
    if onPaper {
      Ink.color(Ink.contrast ? 0x353733 : 0x868a84).setStroke()
    } else {
      Ink.color(0x191a1d, 0.74).setFill()
      NSBezierPath(ovalIn: bounds.insetBy(dx: 2, dy: 2)).fill()
      Ink.color(0xffffff, 0.95).setStroke()
    }
    mark.stroke()
  }

  override func mouseDown(with event: NSEvent) {
    guard let window, let layout = begin?() else { return }
    drag = (window.convertPoint(toScreen: event.locationInWindow), layout)
  }

  override func mouseDragged(with event: NSEvent) {
    guard let window, let drag else { return }
    let point = window.convertPoint(toScreen: event.locationInWindow)
    resize?(drag.layout, NSPoint(x: point.x - drag.start.x, y: point.y - drag.start.y))
  }

  override func mouseUp(with event: NSEvent) { cancelDrag() }
  func cancelDrag() { drag = nil }
}

@MainActor
private final class PanelBrowser: WKWebView {
  override var needsPanelToBecomeKey: Bool { true }
  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

@MainActor
final class VisualPanelWindow: NSObject, NSWindowDelegate {
  private final class ShellView: NSView {
    var onAppearance: (() -> Void)?
    override var isFlipped: Bool { true }
    override func viewDidChangeEffectiveAppearance() {
      super.viewDidChangeEffectiveAppearance()
      onAppearance?()
    }
  }

  static let cornerRadius: CGFloat = 23
  static let headerHeight: CGFloat = 40

  let window: UtilityWindow
  private(set) var state: VisualPanelState
  private(set) var isRetired = false
  private var confirmed = true

  // Host-owned chrome (unspoofable provenance bar)
  private let backdrop: NSVisualEffectView
  private weak var workspacePane: NSView?
  var isEmbedded: Bool { workspacePane != nil }
  var onLeaveWorkspace: (() -> Void)?
  private let shell = ShellView()
  private let header = PanelGrip()
  private let grip = PanelResizeGrip()
  var resizeGrip: NSView { grip }
  private let divider = NSView()
  let titleLabel = label("")
  let ownerRoleLabel = label("", secondary: true)
  let kindBadge = label("", secondary: true)
  let trustBadge = label("", secondary: true)
  let standingMark = PanelStandingMark()
  private(set) lazy var arrangeButton = makeHeaderButton("Layout") { [weak self] in self?.openLayoutMenu() }
  private(set) lazy var dockButton = makeHeaderButton("Dock") { [weak self] in self?.toggleDock() }
  private(set) lazy var hideButton = makeHeaderButton("Hide") { [weak self] in self?.hideWarm() }
  private(set) lazy var retireButton = makeHeaderButton("×") { [weak self] in self?.retire() }

  // Dual content host container (strictly clipped below header)
  private let contentContainer = ShellView()
  private let policyNotice = label("", secondary: true)
  let navigationGuard = VisualPanelNavigationGuard()
  private var dataHost: PanelReportHost?
  private var evidenceHost: EvidenceReportHost?
  private(set) var webView: WKWebView?
  private(set) var surfaceView: SurfaceFrameView?
  private var spv1Reader: SurfaceFrameFetcher?
  private var occlusionObserver: NSObjectProtocol?
  private let framePollTimer = VisualPanelPollTimer()
  var framePollInterval: TimeInterval = 1.0 / 30.0
  private var terminalScroll: NSScrollView?
  private var terminalField: NSTextField?
  private static let terminalMargin = NSEdgeInsets(top: 10, left: 12, bottom: 10, right: 12)
  private(set) lazy var crashBanner = CrashOverlayBanner { [weak self] in
    guard let self else { return }
    self.onRestart?(self.state.descriptor.panelId)
  }

  private(set) var lastLayout: PanelLayout?
  private var detached: PanelLayout?
  private var beforeExpand: PanelLayout?
  private var followsPill = false
  private weak var lastAnchor: NSWindow?
  private var settingFrame = false
  private(set) lazy var drag = WindowDrag { [weak self] in self?.rememberPosition() }
  var onDockChanged: ((String, Bool) -> Void)?
  var onContentIntent: ((String, String) -> Void)?
  var onBlockCall: ((String, String) throws -> Void)?
  /// The message box of the session that owns this panel, when there is one.
  var messageBox: ((String) -> MessagePlacement)? {
    didSet { dataHost?.model.messageBox = messageBox }
  }
  var onHideWarm: ((String) -> Void)?
  var onKeepAsPill: ((_ panel: String, _ floating: Bool) -> Void)?
  var onRetire: ((String) -> Void)?
  var onRestart: ((String) -> Void)?
  var onCrash: ((String) -> Void)?

  var panelId: String { state.descriptor.panelId }
  var isVisible: Bool { state.visibility == .visible && !isRetired }
  var isFramePollingActive: Bool { framePollTimer.isActive }
  var lastSurfaceSeq: UInt32? { spv1Reader?.lastSeq }

  struct NativeDataRowSummary: Equatable, Sendable {
    let label: String
    let value: String
    let failed: Bool
  }

  var nativeDataRows: [NativeDataRowSummary] {
    state.descriptor.dataPanel?.drawn.map {
      NativeDataRowSummary(label: $0.label, value: $0.value, failed: $0.failed)
    } ?? []
  }

  var hasNativeDataHost: Bool { dataHost != nil }
  var blockModel: BlockPanelModel? { dataHost?.model }
  var headerFrame: NSRect { header.frame }
  var contentFrame: NSRect { contentContainer.frame }

  init(descriptor: VisualPanelDescriptor) {
    self.state = VisualPanelState(descriptor: descriptor)
    let initialSize = NSSize(
      width: max(320, descriptor.preferredSize.width),
      height: max(220, descriptor.preferredSize.height))
    window = UtilityWindow(title: descriptor.title, size: initialSize, interactive: true)
    window.appearance = NSAppearance(named: .darkAqua)
    window.becomesKeyOnlyIfNeeded = true

    backdrop = NSVisualEffectView(frame: NSRect(origin: .zero, size: initialSize))
    super.init()
    window.styleMask.insert(.resizable)
    window.minSize = NSSize(width: 320, height: 220)
    window.isMovableByWindowBackground = false
    window.delegate = self
    backdrop.material = .popover
    backdrop.state = .active
    backdrop.blendingMode = .behindWindow
    backdrop.wantsLayer = true
    backdrop.round(Self.cornerRadius)
    backdrop.layer?.masksToBounds = true
    backdrop.layer?.borderWidth = 0.85
    backdrop.layer?.borderColor = Ink.color(0xffffff, Ink.contrast ? 0.65 : 0.15).cgColor
    backdrop.autoresizingMask = [.width, .height]

    shell.autoresizingMask = [.width, .height]
    shell.frame = backdrop.bounds
    backdrop.addSubview(shell)
    window.contentView = backdrop

    configureHeader()
    contentContainer.wantsLayer = true
    contentContainer.layer?.masksToBounds = true
    policyNotice.alignment = .center
    policyNotice.textColor = Ink.coral
    policyNotice.lineBreakMode = .byWordWrapping
    policyNotice.maximumNumberOfLines = 3
    policyNotice.isHidden = true
    contentContainer.addSubview(policyNotice)
    contentContainer.addSubview(crashBanner)

    shell.addSubview(header)
    shell.addSubview(divider)
    shell.addSubview(contentContainer)
    grip.toolTip = "Resize panel"
    grip.setAccessibilityElement(true)
    grip.setAccessibilityRole(.growArea)
    grip.setAccessibilityLabel("Resize panel")
    grip.begin = { [weak self] in self?.lastLayout }
    grip.resize = { [weak self] initial, delta in
      guard let self, self.isVisible,
        let layout = initial.resizedFromBottomRight(delta: delta, minimum: self.window.minSize)
      else { return }
      self.followsPill = false
      self.beforeExpand = nil
      self.detached = layout
      self.setLayout(layout)
    }
    shell.addSubview(grip, positioned: .above, relativeTo: contentContainer)

    window.escape = { [weak self] in self?.hideWarm() }
    shell.onAppearance = { [weak self] in self?.styleHeader() }

    configureContentHost(for: descriptor)
    refreshHeader()
    layoutViews()
  }

  private func makeHeaderButton(_ title: String, action: @escaping () -> Void) -> Button {
    let button = Button(title, action)
    button.isBordered = false
    button.font = .systemFont(ofSize: 11, weight: .medium)
    button.contentTintColor = Ink.lavender
    button.wantsLayer = true
    button.layer?.cornerRadius = 6
    button.layer?.cornerCurve = .continuous
    button.layer?.backgroundColor = Ink.color(0xffffff, 0.08).cgColor
    button.layer?.borderWidth = 0.5
    button.layer?.borderColor = Ink.color(0xffffff, 0.09).cgColor
    return button
  }

  private func configureHeader() {
    header.wantsLayer = true
    header.layer?.backgroundColor = Ink.color(0x1f1f24, 0.78).cgColor
    divider.wantsLayer = true
    divider.layer?.backgroundColor = Ink.color(0xffffff, Ink.contrast ? 0.5 : 0.12).cgColor

    titleLabel.font = .monospacedDigitSystemFont(ofSize: 12.5, weight: .semibold)
    titleLabel.textColor = Ink.paper
    titleLabel.lineBreakMode = .byTruncatingTail

    ownerRoleLabel.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
    ownerRoleLabel.textColor = Ink.muted
    ownerRoleLabel.lineBreakMode = .byTruncatingTail

    kindBadge.font = .systemFont(ofSize: 11, weight: .medium)
    kindBadge.textColor = Ink.lavender
    kindBadge.alignment = .center
    kindBadge.wantsLayer = true
    kindBadge.layer?.cornerRadius = 5
    kindBadge.layer?.cornerCurve = .continuous
    kindBadge.layer?.backgroundColor = Ink.color(0xffffff, 0.08).cgColor
    kindBadge.layer?.borderWidth = 0.5
    kindBadge.layer?.borderColor = Ink.color(0xffffff, 0.1).cgColor

    trustBadge.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
    trustBadge.alignment = .center
    trustBadge.wantsLayer = true
    trustBadge.layer?.cornerRadius = 6
    trustBadge.layer?.cornerCurve = .continuous
    trustBadge.layer?.borderWidth = 0.75

    header.toggleSize = { [weak self] in self?.arrange(.expand) }
    header.didDrag = { [weak self] in self?.rememberPosition() }
    arrangeButton.toolTip = "Panel layout"
    arrangeButton.setAccessibilityLabel("Panel layout")
    dockButton.toolTip = "Dock or undock panel"
    hideButton.toolTip = "Hide panel (keeps warm · Esc)"
    retireButton.toolTip = "Close and retire panel"
    retireButton.setAccessibilityLabel("Close panel")
    retireButton.contentTintColor = Ink.coral

    for view: NSView in [
      titleLabel, ownerRoleLabel, kindBadge, trustBadge, standingMark, arrangeButton, dockButton, hideButton, retireButton,
    ] {
      header.addSubview(view)
    }
  }

  private func configureContentHost(for descriptor: VisualPanelDescriptor) {
    if descriptor.privateContent && descriptor.nonce == nil {
      tearDownContentViews()
      policyNotice.stringValue = "Private panel unavailable"
      policyNotice.isHidden = false
      return
    }
    policyNotice.isHidden = true
    if let evidence = descriptor.evidenceView {
      if let host = evidenceHost {
        host.show(evidence)
      } else {
        let host = EvidenceReportHost(evidence)
        host.frame = contentContainer.bounds
        contentContainer.addSubview(host, positioned: .below, relativeTo: policyNotice)
        evidenceHost = host
      }
      return
    }
    if let data = descriptor.dataPanel {
      if let host = dataHost {
        host.model.show(data)
      } else {
        let model = BlockPanelModel(data) { [weak self] detail in
          guard let self, let send = self.onBlockCall else { throw BlockCallRefusal.notConnected }
          try send(self.panelId, detail)
        }
        model.messageBox = messageBox
        let host = PanelReportHost(model: model)
        host.frame = contentContainer.bounds
        contentContainer.addSubview(host, positioned: .below, relativeTo: policyNotice)
        dataHost = host
      }
      return
    }
    if descriptor.usesSPV1Surface {
      ensureSurfaceView()
      configureSPV1Reader(for: descriptor)
      return
    }
    switch descriptor.kind {
    case .glyph, .localApp:
      ensureWebView()
      loadWebContent(descriptor)
    case .runeApp:
      ensureSurfaceView()
      configureSPV1Reader(for: descriptor)
    case .terminal:
      ensureTerminalView()
      changeTerminal { _, field in field.stringValue = descriptor.terminalText ?? "" }
    }
  }

  private func ensureWebView() {
    if webView != nil { return }
    let config = WKWebViewConfiguration()
    config.websiteDataStore = .nonPersistent()
    config.userContentController.add(
      navigationGuard, contentWorld: InlinePanelIntent.world, name: InlinePanelIntent.name)
    navigationGuard.onControl = { [weak self] web, body in
      guard let self, self.webView === web, self.isVisible, !self.state.crashed,
        let detail = InlinePanelIntent.detail(body, panel: self.state.descriptor)
      else { return }
      self.onContentIntent?(self.panelId, detail)
    }
    navigationGuard.onEnded = { [weak self] web in
      guard let self, self.webView === web else { return }
      self.onCrash?(self.panelId)
    }
    let view = PanelBrowser(frame: contentContainer.bounds, configuration: config)
    view.navigationDelegate = navigationGuard
    view.setValue(false, forKey: "drawsBackground")
    contentContainer.addSubview(view, positioned: .below, relativeTo: policyNotice)
    webView = view
  }

  private func ensureSurfaceView() {
    if surfaceView != nil { return }
    let view = SurfaceFrameView(frame: contentContainer.bounds)
    contentContainer.addSubview(view, positioned: .below, relativeTo: policyNotice)
    surfaceView = view
  }

  private func configureSPV1Reader(for descriptor: VisualPanelDescriptor) {
    guard descriptor.usesSPV1Surface else {
      stopFramePolling()
      spv1Reader = nil
      return
    }
    let trimmedPath = descriptor.shmPath?.trimmingCharacters(in: .whitespacesAndNewlines)
    guard let shmPath = trimmedPath, !shmPath.isEmpty else {
      stopFramePolling()
      spv1Reader = nil
      return
    }
    if spv1Reader?.path != shmPath {
      spv1Reader = SurfaceFrameFetcher(path: shmPath)
    }
    if isVisible {
      _ = pollSurfaceFrameNow()
      startFramePollingIfNeeded()
    }
  }

  /// Polls the configured `SPV1` SHM file once and feeds a newly-sequenced BGRA frame into
  /// `SurfaceFrameView`. Returns `true` iff a new frame was rendered.
  @discardableResult
  func pollSurfaceFrameNow() -> Bool {
    guard !isRetired, let reader = spv1Reader, let surfaceView else { return false }
    guard let image = reader.readNow() else { return false }
    surfaceView.updateFrame(cgImage: image)
    return true
  }

  /// Whether the window that shows the surface is on screen: not miniaturized and not fully covered.
  private var surfaceOnScreen: Bool {
    // A surface not yet in a window keeps polling, as before; only a known hidden window pauses it.
    guard let host = surfaceView?.window else { return true }
    return !host.isMiniaturized && host.occlusionState.contains(.visible)
  }

  /// Polls frames off the main thread while the panel is visible and its window is on screen.
  private func startFramePollingIfNeeded() {
    guard isVisible, spv1Reader != nil else { return }
    observeSurfaceOcclusion()
    guard surfaceOnScreen else {
      stopFramePolling()
      return
    }
    fetchSurfaceFrame()
    guard !framePollTimer.isActive else { return }
    framePollTimer.start(interval: framePollInterval) { [weak self] in
      guard let self, self.isVisible, self.surfaceOnScreen else {
        self?.stopFramePolling()
        return
      }
      self.fetchSurfaceFrame()
    }
  }

  private func fetchSurfaceFrame() {
    guard let fetcher = spv1Reader else { return }
    fetcher.fetch { [weak self] delivery in
      guard let self, !self.isRetired, self.spv1Reader === fetcher else { return }
      self.surfaceView?.updateFrame(cgImage: delivery.image)
    }
  }

  /// Restarts polling when the surface's window is shown again after being covered or miniaturized.
  private func observeSurfaceOcclusion() {
    guard occlusionObserver == nil else { return }
    occlusionObserver = NotificationCenter.default.addObserver(
      forName: NSWindow.didChangeOcclusionStateNotification, object: nil, queue: .main
    ) { [weak self] note in
      let window = note.object as? NSWindow
      MainActor.assumeIsolated {
        guard let self, let window, window === self.surfaceView?.window else { return }
        if self.surfaceOnScreen { self.startFramePollingIfNeeded() } else { self.stopFramePolling() }
      }
    }
  }

  private func stopFramePolling() {
    framePollTimer.stop()
  }

  private func ensureTerminalView() {
    if terminalScroll != nil { return }
    let scroll = NSScrollView(frame: contentContainer.bounds)
    scroll.drawsBackground = false
    scroll.borderType = .noBorder
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.scrollerStyle = .overlay
    scroll.automaticallyAdjustsContentInsets = false
    scroll.contentInsets = Self.terminalMargin
    let field = NSTextField(wrappingLabelWithString: "")
    field.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
    field.textColor = Ink.paper
    field.isSelectable = true
    scroll.documentView = field
    contentContainer.addSubview(scroll, positioned: .below, relativeTo: policyNotice)
    terminalScroll = scroll
    terminalField = field
  }

  /// The text is as tall as its lines. The newest line stays in view until the person scrolls up.
  private func changeTerminal(_ change: (NSScrollView, NSTextField) -> Void) {
    guard let scroll = terminalScroll, let field = terminalField else { return }
    let clip = scroll.contentView
    let following = clip.bounds.maxY >= field.frame.maxY
    change(scroll, field)
    let margin = Self.terminalMargin
    let width = max(0, scroll.bounds.width - margin.left - margin.right)
    let lines = field.sizeThatFits(NSSize(width: width, height: .greatestFiniteMagnitude)).height
    field.frame = NSRect(x: 0, y: 0, width: width, height: lines)
    guard following else { return }
    clip.scroll(to: NSPoint(x: -margin.left, y: max(-margin.top, lines + margin.bottom - scroll.bounds.height)))
    scroll.reflectScrolledClipView(clip)
  }

  private func loadWebContent(_ descriptor: VisualPanelDescriptor) {
    guard let webView else { return }
    let controller = webView.configuration.userContentController
    controller.removeAllUserScripts()
    if let revision = InlinePanelIntent.identity(descriptor) {
      controller.addUserScript(InlinePanelIntent.script(revision: revision))
    }
    policyNotice.isHidden = true
    webView.isHidden = false

    if descriptor.kind == .glyph, let html = descriptor.inlineHTML, descriptor.url == nil {
      navigationGuard.allowedOrigin = nil
      navigationGuard.nonce = nil
      navigationGuard.allowInlineAboutBlank = true
      webView.loadHTMLString(VisualPanelURLPolicy.sandboxedInlineHTML(html), baseURL: nil)
      return
    }

    if let request = VisualPanelURLPolicy.authorizedRequest(
      url: descriptor.url, nonce: descriptor.nonce)
    {
      navigationGuard.allowedOrigin = descriptor.url
      navigationGuard.nonce = descriptor.nonce
      navigationGuard.allowInlineAboutBlank = false
      webView.load(request)
    } else if descriptor.url != nil {
      navigationGuard.allowedOrigin = nil
      navigationGuard.nonce = nil
      navigationGuard.allowInlineAboutBlank = false
      webView.isHidden = true
      policyNotice.stringValue =
        "Blocked by security policy: only loopback http://127.0.0.1:<port> or http://localhost:<port> with a per-panel nonce is permitted."
      policyNotice.isHidden = false
    } else if let html = descriptor.inlineHTML {
      navigationGuard.allowedOrigin = nil
      navigationGuard.nonce = nil
      navigationGuard.allowInlineAboutBlank = true
      webView.loadHTMLString(VisualPanelURLPolicy.sandboxedInlineHTML(html), baseURL: nil)
    }
  }

  private var isInlinePanel: Bool {
    state.descriptor.kind == .localApp && state.descriptor.inlineHTML != nil && state.descriptor.url == nil
  }

  private var isDocumentPanel: Bool {
    let descriptor = state.descriptor
    return isInlinePanel || descriptor.evidenceView != nil
      || (descriptor.kind == .localApp && descriptor.url != nil)
      || isMeasurementPage
  }

  private var isMeasurementPage: Bool {
    let descriptor = state.descriptor
    return descriptor.kind == .glyph && descriptor.url == nil
      && descriptor.inlineHTML?.hasPrefix("<!--synth-measurements-->") == true
  }

  private var provenance: String {
    let descriptor = state.descriptor
    return [descriptor.kind.label, PanelOwner.name(descriptor.ownerRole), descriptor.trust.label]
      .compactMap { $0 }.joined(separator: " · ")
  }

  /// The app draws these itself or gives their page both looks. Another web page brings its own white paper.
  private var hasAppLook: Bool {
    state.descriptor.evidenceView != nil || state.descriptor.dataPanel != nil || isMeasurementPage
  }

  /// Nil: the look of the app, or of the pane that holds the panel.
  private var look: NSAppearance? { hasAppLook ? nil : NSAppearance(named: .darkAqua) }

  private var isDark: Bool { shell.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua }

  private func headerTint(_ trust: VisualPanelTrust) -> NSColor {
    guard isDocumentPanel, !(hasAppLook && isDark) else { return trust.badgeTint }
    return trust.badgeTintLight
  }

  // The host always paints trust and the window controls outside the web view.
  private func styleHeader() {
    let paper = isDocumentPanel, native = hasAppLook
    if window.appearance != look { window.appearance = look }
    if isEmbedded, backdrop.appearance != look { backdrop.appearance = look }
    grip.onPaper = paper
    let controls = native ? WorkspaceType.sidebar : Ink.color(Ink.contrast ? 0x171916 : 0x555955)
    header.appearance = native ? nil : NSAppearance(named: paper ? .aqua : .darkAqua)
    crashBanner.appearance = header.appearance
    shell.effectiveAppearance.performAsCurrentDrawingAppearance {
      header.layer?.backgroundColor = (native ? .textBackgroundColor : paper ? NSColor.white : Ink.color(0x1f1f24, 0.78)).cgColor
      divider.layer?.backgroundColor = (native ? .separatorColor : paper
        ? Ink.color(Ink.contrast ? 0x787a76 : 0xe5e6e3)
        : Ink.color(0xffffff, Ink.contrast ? 0.5 : 0.12)).cgColor
    }
    titleLabel.textColor = native ? WorkspaceType.body : paper ? Ink.color(0x161815) : Ink.paper
    titleLabel.toolTip = [state.descriptor.title, provenance].joined(separator: " · ")
    titleLabel.setAccessibilityHelp(provenance)
    ownerRoleLabel.isHidden = paper
    trustBadge.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
    trustBadge.layer?.borderWidth = paper ? 0.6 : 0.85
    let tint = headerTint(state.descriptor.trust)
    trustBadge.textColor = tint
    trustBadge.layer?.backgroundColor = tint.withAlphaComponent(paper ? 0.09 : 0.16).cgColor
    trustBadge.layer?.borderColor = tint.withAlphaComponent(paper ? 0.28 : 0.48).cgColor
    for button in [hideButton, retireButton, arrangeButton, dockButton] {
      button.layer?.backgroundColor = Ink.color(0xffffff, paper ? 0 : 0.08).cgColor
      button.layer?.borderWidth = paper ? 0 : 0.5
      button.layer?.borderColor = Ink.color(0xffffff, paper ? 0 : 0.09).cgColor
      button.contentTintColor = paper ? controls : Ink.lavender
      if !paper { button.imagePosition = .noImage }
    }
    if paper {
      arrangeButton.symbol("ellipsis", help: "Panel layout", size: 14, tint: controls)
      dockButton.symbol("arrow.up.forward.app", help: "Open as a floating panel", size: 13, tint: controls)
      retireButton.symbol("xmark", help: "Close and retire panel", size: 11, tint: controls)
    }
  }

  func refreshHeader(confirmed: Bool) {
    self.confirmed = confirmed
    refreshHeader()
  }

  func refreshHeader() {
    let descriptor = state.descriptor
    window.title = descriptor.title
    titleLabel.stringValue = descriptor.title
    ownerRoleLabel.stringValue = PanelOwner.name(descriptor.ownerRole).map { "· \($0)" } ?? ""
    kindBadge.stringValue = descriptor.kind.label
    trustBadge.stringValue = descriptor.trust.label
    trustBadge.toolTip = descriptor.trust.help
    trustBadge.setAccessibilityLabel(descriptor.trust.help)
    switch PanelHeaderMark(
      trust: descriptor.trust, state: confirmed ? descriptor.dataPanel?.state : descriptor.dataPanel?.state?.lastReported, evidence: descriptor.evidenceView
    ) {
    case .none:
      trustBadge.isHidden = true
      standingMark.show(nil)
    case .trust:
      trustBadge.isHidden = false
      standingMark.show(nil)
    case .standing(let state):
      trustBadge.isHidden = true
      standingMark.show(state)
    case .evidence(let content):
      trustBadge.isHidden = true
      standingMark.show(content)
    }
    dockButton.title = isEmbedded ? "Float" : state.docked ? "Undock" : "Dock"
    dockButton.toolTip = isEmbedded ? "Open as a floating panel" : "Dock or undock panel"
    dockButton.setAccessibilityLabel(dockButton.title)
    styleHeader()
    layoutViews()
  }

  func layoutViews() {
    if let pane = workspacePane {
      backdrop.frame = pane.bounds
    }
    let size = workspacePane?.bounds.size ?? window.contentView?.bounds.size ?? window.frame.size
    let width = size.width
    let height = size.height
    shell.frame = NSRect(origin: .zero, size: size)
    header.frame = NSRect(x: 0, y: 0, width: width, height: Self.headerHeight)
    divider.frame = NSRect(x: 0, y: Self.headerHeight, width: width, height: 1)

    let btnY: CGFloat = 8
    let btnH: CGFloat = 24
    let retireW: CGFloat = 24
    hideButton.isHidden = isInlinePanel && !isEmbedded
    let hideW: CGFloat = hideButton.isHidden ? 0 : 44
    let compact = isDocumentPanel || width < 476
    let dockW: CGFloat = isEmbedded ? (isDocumentPanel ? 26 : 48) : state.docked ? 56 : 44
    let rightPad: CGFloat = 12
    retireButton.frame = NSRect(x: width - rightPad - retireW, y: btnY, width: retireW, height: btnH)
    hideButton.frame = NSRect(x: retireButton.frame.minX - 6 - hideW, y: btnY, width: hideW, height: btnH)
    dockButton.frame = NSRect(x: hideButton.frame.minX - 6 - dockW, y: btnY, width: dockW, height: btnH)
    dockButton.isHidden = compact && !isEmbedded
    let layoutW: CGFloat = compact ? 26 : 54
    arrangeButton.title = compact ? "⋯" : "Layout"
    let edge = hideButton.isHidden ? retireButton.frame.minX
      : compact ? hideButton.frame.minX : dockButton.frame.minX
    arrangeButton.frame = NSRect(x: edge - 6 - layoutW, y: btnY, width: layoutW, height: btnH)

    arrangeButton.isHidden = isEmbedded
    let mark: NSView? = !trustBadge.isHidden ? trustBadge : standingMark.isHidden ? nil : standingMark
    let markW = trustBadge.isHidden ? standingMark.width
      : min(136, max(48, ceil(trustBadge.intrinsicContentSize.width) + 16))
    let controlsEdge = isEmbedded ? dockButton.frame.minX : arrangeButton.frame.minX
    let markEdge = mark == nil ? controlsEdge : controlsEdge - 8 - markW
    mark?.frame = NSRect(x: markEdge, y: 11, width: markW, height: 18)

    let kindW = min(76, max(48, ceil(kindBadge.intrinsicContentSize.width) + 14))
    kindBadge.frame = NSRect(x: markEdge - 6 - kindW, y: 11, width: kindW, height: 18)

    kindBadge.isHidden = isDocumentPanel || width < 408
    let leftLimit = max(0, (kindBadge.isHidden ? markEdge : kindBadge.frame.minX) - 20)
    let roleW = compact || ownerRoleLabel.stringValue.isEmpty
      ? 0 : min(leftLimit * 0.4, ceil(ownerRoleLabel.intrinsicContentSize.width) + 4)
    let available = max(0, leftLimit - roleW - (roleW > 0 ? 6 : 0))
    // NSTextField adds horizontal cell insets to the measured glyph run.
    let cellWidth = titleLabel.cell?.cellSize.width ?? titleLabel.intrinsicContentSize.width
    let titleW = isDocumentPanel ? min(available, ceil(cellWidth) + 12) : available
    titleLabel.frame = NSRect(x: 14, y: 10, width: titleW, height: 19)
    if isDocumentPanel, let mark {
      mark.frame.origin.x = min(mark.frame.minX, titleLabel.frame.maxX + 4)
    }
    ownerRoleLabel.frame = NSRect(x: titleLabel.frame.maxX + 6, y: 12, width: roleW, height: 16)

    let bodyY = Self.headerHeight + 1
    let bodyH = max(0, height - bodyY)
    contentContainer.frame = NSRect(x: 0, y: bodyY, width: width, height: bodyH)
    grip.frame = NSRect(x: width - 31, y: height - 31, width: 28, height: 28)
    dataHost?.frame = contentContainer.bounds
    evidenceHost?.frame = contentContainer.bounds
    webView?.frame = contentContainer.bounds
    surfaceView?.frame = contentContainer.bounds
    changeTerminal { scroll, _ in scroll.frame = contentContainer.bounds }
    policyNotice.frame = NSRect(
      x: 20, y: max(16, bodyH / 2 - 28), width: max(40, width - 40), height: 56)
    crashBanner.frame = NSRect(x: 12, y: 12, width: max(120, width - 24), height: CrashOverlayBanner.height)
  }

  /// Computes a clamped `PanelLayout` placing the panel cleanly beside or below the pill.
  static func computeLayout(
    beside pillFrame: NSRect?,
    preferred: NSSize,
    area: NSRect,
    display: String,
    slotIndex: Int
  ) -> PanelLayout? {
    guard !area.isEmpty, area.width > 0, area.height > 0 else { return nil }
    let clampedW = min(area.width, ceil(preferred.width))
    let clampedH = min(area.height, ceil(preferred.height))
    let gap: CGFloat = 12
    let cascade = CGFloat(max(0, slotIndex)) * 28

    var desiredMinX: CGFloat
    var desiredMaxY: CGFloat
    if let pill = pillFrame {
      let rightX = pill.maxX + gap + cascade
      let leftX = pill.minX - gap - clampedW - cascade
      if rightX + clampedW <= area.maxX {
        desiredMinX = rightX
        desiredMaxY = min(area.maxY, pill.maxY - cascade)
      } else if leftX >= area.minX {
        desiredMinX = leftX
        desiredMaxY = min(area.maxY, pill.maxY - cascade)
      } else if pill.minY - gap - clampedH >= area.minY {
        desiredMinX = pill.minX + cascade
        desiredMaxY = pill.minY - gap
      } else {
        desiredMinX = pill.minX + cascade
        desiredMaxY = area.maxY - gap - cascade
      }
    } else {
      desiredMinX = area.maxX - clampedW - 24 - cascade
      desiredMaxY = area.maxY - 24 - cascade
    }

    let availW = max(1, area.width - clampedW)
    let availH = max(1, area.height - clampedH)
    let xFraction = Double((desiredMinX - area.minX) / availW)
    let yFraction = Double((area.maxY - desiredMaxY) / availH)
    return PanelLayout(
      display: display, area: area, preferred: preferred, x: xFraction, y: yFraction)
  }

  enum Arrangement: String, CaseIterable {
    case left = "Left half"
    case right = "Right half"
    case center = "Center"
    case expand = "Expand"
  }

  private func openLayoutMenu() {
    layoutMenu().popUp(positioning: nil, at: NSPoint(x: 0, y: -4), in: arrangeButton)
  }

  func layoutMenu() -> NSMenu {
    let menu = NSMenu()
    if isDocumentPanel {
      let source = menu.addItem(withTitle: provenance, action: nil, keyEquivalent: "")
      source.isEnabled = false
      menu.addItem(.separator())
    }
    for item in Arrangement.allCases {
      let title = item == .expand && beforeExpand != nil ? "Restore" : item.rawValue
      let entry = menu.addItem(withTitle: title, action: #selector(chooseLayout(_:)), keyEquivalent: "")
      entry.representedObject = item.rawValue
      entry.target = self
    }
    if dockButton.isHidden {
      menu.addItem(.separator())
      let dock = menu.addItem(withTitle: dockButton.title, action: #selector(chooseLayout(_:)), keyEquivalent: "")
      dock.target = self
    }
    if hideButton.isHidden {
      let hide = menu.addItem(withTitle: "Hide", action: #selector(hideFromMenu), keyEquivalent: "")
      hide.target = self
    }
    menu.addItem(.separator())
    PillMenu.addKeep(to: menu) { [weak self] floating in
      guard let self else { return }
      self.onKeepAsPill?(self.panelId, floating)
    }
    return menu
  }

  @objc private func hideFromMenu() {
    hideWarm()
  }

  @objc private func chooseLayout(_ sender: NSMenuItem) {
    if let key = sender.representedObject as? String, let item = Arrangement(rawValue: key) {
      arrange(item)
    } else {
      toggleDock()
    }
  }

  func arrange(_ item: Arrangement, area explicitArea: NSRect? = nil, display explicitDisplay: String? = nil) {
    guard !isRetired, let previous = lastLayout else { return }
    let area = explicitArea ?? window.screen?.visibleFrame ?? previous.area
    let display = explicitDisplay ?? window.screen?.stableName ?? previous.display
    let layout: PanelLayout?
    switch item {
    case .left, .right:
      layout = PanelBounds(x: item == .left ? 0 : 0.5, y: 0, w: 0.5, h: 1)
        .layout(in: area, display: display, minimum: window.minSize)
    case .center:
      layout = PanelLayout(display: display, area: area, preferred: window.frame.size, x: 0.5, y: 0.5)
    case .expand:
      if let restore = beforeExpand {
        layout = restore.fitted(to: area, display: display)
      } else {
        layout = PanelLayout(display: display, area: area, preferred: area.size, x: 0, y: 0)
      }
    }
    guard let layout else { return }
    beforeExpand = item == .expand && beforeExpand == nil ? previous : nil
    followsPill = false
    detached = layout
    setLayout(layout)
  }

  private func setLayout(_ layout: PanelLayout) {
    settingFrame = true
    defer { settingFrame = false }
    lastLayout = layout
    if window.frame != layout.frame {
      window.setFrame(layout.frame, display: false)
    }
    layoutViews()
  }

  func windowWillMove(_ notification: Notification) {
    if !settingFrame { drag.began() }
  }

  func windowDidMove(_ notification: Notification) {
    if !settingFrame, !window.inLiveResize { drag.stepped() }
  }

  func windowDidResize(_ notification: Notification) {
    if !settingFrame { layoutViews() }
  }

  func windowDidEndLiveResize(_ notification: Notification) {
    rememberPosition()
  }

  private func rememberPosition() {
    guard !settingFrame, !isRetired, let screen = window.screen else { return }
    followsPill = false
    beforeExpand = nil
    clampToDisplay(area: screen.visibleFrame, display: screen.stableName)
    detached = lastLayout
  }

  func place(
    beside pill: NSWindow?, area explicitArea: NSRect? = nil, display explicitDisplay: String? = nil,
    slotIndex: Int = 0, others: [NSRect] = []
  ) {
    guard !isEmbedded, !window.inLiveResize, !grip.dragging, !drag.isMoving else { return }
    lastAnchor = pill
    let placedScreen = detached.flatMap { layout in
      NSScreen.screens.first { $0.stableName == layout.display }
    }
    let screen = placedScreen ?? pill?.screen ?? window.screen ?? NSScreen.main ?? NSScreen.screens.first
    let area = explicitArea ?? screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
    let display = explicitDisplay ?? screen?.stableName ?? "main"
    if let saved = detached?.fitted(to: area, display: display) {
      detached = saved
      setLayout(saved)
      return
    }
    if !followsPill, let requested = state.descriptor.requestedBounds?.layout(
      in: area, display: display, minimum: window.minSize)
    {
      setLayout(requested.clear(of: pill?.frame, others: others, title: Self.headerHeight))
      return
    }
    let preferred = NSSize(
      width: max(320, state.descriptor.preferredSize.width),
      height: max(220, state.descriptor.preferredSize.height))
    guard
      let layout = Self.computeLayout(
        beside: pill?.frame, preferred: preferred, area: area, display: display, slotIndex: slotIndex)
    else { return }
    setLayout(layout.clear(of: pill?.frame, others: others, title: Self.headerHeight))
  }

  /// True where the person chose the place, or holds the panel now.
  var placedByPerson: Bool { detached != nil || window.inLiveResize || grip.dragging || drag.isMoving }

  /// The size the session asked for, on a display of this AREA.
  func wantedSize(in area: NSRect) -> NSSize {
    if let asked = state.descriptor.requestedBounds?.layout(in: area, display: "", minimum: window.minSize) {
      return asked.frame.size
    }
    return NSSize(
      width: max(320, state.descriptor.preferredSize.width), height: max(220, state.descriptor.preferredSize.height))
  }

  func stand(at frame: NSRect, beside anchor: NSWindow, area: NSRect, display: String) {
    lastAnchor = anchor
    setLayout(.standing(at: frame, in: area, display: display))
  }

  func clampToDisplay(area: NSRect, display: String) {
    let currentSize = window.frame.size
    let clampedW = min(area.width, max(1, ceil(currentSize.width)))
    let clampedH = min(area.height, max(1, ceil(currentSize.height)))
    let availW = max(1, area.width - clampedW)
    let availH = max(1, area.height - clampedH)
    let xFrac = Double((window.frame.minX - area.minX) / availW)
    let yFrac = Double((area.maxY - window.frame.maxY) / availH)
    guard
      let layout = PanelLayout(
        display: display, area: area, preferred: currentSize, x: xFrac, y: yFrac)
    else { return }
    setLayout(layout)
  }

  /// Move the complete native host, including the trusted header and the original
  /// WebKit or shared-frame view. No URL, credential or private content is copied.
  @discardableResult
  func embed(in pane: NSView) -> Bool {
    guard isVisible, !isRetired, !grip.dragging, !window.inLiveResize,
      workspacePane == nil || workspacePane === pane else { return false }
    window.orderOut(nil)
    if workspacePane == nil {
      window.contentView = nil
      workspacePane = pane
      backdrop.appearance = look
      backdrop.round(0)
      backdrop.layer?.borderWidth = 0
      header.draggable = false
      grip.isHidden = true
      pane.addSubview(backdrop)
    }
    backdrop.frame = pane.bounds
    layoutViews()
    refreshHeader()
    // The floating window was hidden when show() checked occlusion.
    startFramePollingIfNeeded()
    return true
  }

  func releaseFromWorkspace(float: Bool) {
    guard isEmbedded else { return }
    let callback = onLeaveWorkspace
    onLeaveWorkspace = nil
    workspacePane = nil
    backdrop.removeFromSuperview()
    backdrop.round(Self.cornerRadius)
    backdrop.layer?.borderWidth = 0.85
    header.draggable = true
    grip.isHidden = false
    backdrop.frame = NSRect(origin: .zero, size: window.frame.size)
    window.contentView = backdrop
    layoutViews()
    refreshHeader()
    if float && isVisible {
      place(beside: lastAnchor)
      window.orderFrontRegardless()
    }
    callback?()
  }

  /// Explicit recall may raise a normal-level panel once. Refresh preserves stacking.
  func show(
    beside pill: NSWindow? = nil,
    area: NSRect? = nil,
    display: String? = nil,
    slotIndex: Int = 0,
    others: [NSRect] = [],
    orderWindow: Bool = true,
    userInitiated: Bool = false
  ) {
    guard !isRetired else { return }
    state.visibility = .visible
    state.unreadActivity = false
    place(beside: pill, area: area, display: display, slotIndex: slotIndex, others: others)
    if orderWindow && !isEmbedded {
      if userInitiated {
        window.orderFrontRegardless()
      } else {
        window.presentUpdate()
      }
    }
    startFramePollingIfNeeded()
  }

  /// Hides the window while keeping `WKWebView` / `SurfaceFrameView` warm and intact.
  func hideWarm() {
    guard !isRetired else { return }
    grip.cancelDrag()
    stopFramePolling()
    let wasVisible = state.visibility == .visible
    state.visibility = .hiddenWarm
    releaseFromWorkspace(float: false)
    window.orderOut(nil)
    if wasVisible {
      onHideWarm?(panelId)
    }
  }

  func toggleDock() {
    guard !isRetired else { return }
    if isEmbedded { releaseFromWorkspace(float: true); return }
    state.docked.toggle()
    followsPill = state.docked
    beforeExpand = nil
    detached = state.docked ? nil : lastLayout
    if isVisible && state.docked { place(beside: lastAnchor) }
    refreshHeader()
    onDockChanged?(panelId, state.docked)
  }

  func setDocked(_ docked: Bool) {
    guard !isRetired, state.docked != docked else { return }
    state.docked = docked
    refreshHeader()
  }

  func setUnreadActivity(_ unread: Bool) {
    guard !isRetired else { return }
    state.unreadActivity = unread
  }

  /// Maximum encoded PNG payload size accepted by `captureScreenshotPNG(to:maxBytes:)`.
  nonisolated static let maxScreenshotBytes: Int = 10 * 1024 * 1024

  /// Captures the floating panel's host provenance header, trust badge, and content container
  /// strictly inside the app process via AppKit view caching — zero Screen Recording TCC prompt.
  func captureScreenshotPNG(
    to url: URL,
    maxBytes: Int = VisualPanelWindow.maxScreenshotBytes
  ) throws -> VisualPanelScreenshotReceipt {
    guard !isRetired else {
      throw VisualPanelScreenshotError.panelRetired(panelId)
    }
    guard !state.descriptor.privateContent else {
      throw VisualPanelScreenshotError.privateContent
    }
    guard url.isFileURL, !url.path.isEmpty, !url.hasDirectoryPath else {
      throw VisualPanelScreenshotError.invalidDestinationPath
    }
    if state.descriptor.usesSPV1Surface {
      _ = pollSurfaceFrameNow()
    }
    layoutViews()
    guard let contentView = isEmbedded ? backdrop : window.contentView else {
      throw VisualPanelScreenshotError.emptyContentBounds
    }
    contentView.layoutSubtreeIfNeeded()
    let bounds = contentView.bounds
    guard !bounds.isEmpty, bounds.width > 0, bounds.height > 0 else {
      throw VisualPanelScreenshotError.emptyContentBounds
    }
    guard let bitmapRep = contentView.bitmapImageRepForCachingDisplay(in: bounds) else {
      throw VisualPanelScreenshotError.bitmapCaptureFailed
    }
    bitmapRep.size = bounds.size
    contentView.cacheDisplay(in: bounds, to: bitmapRep)
    guard bitmapRep.pixelsWide > 0, bitmapRep.pixelsHigh > 0 else {
      throw VisualPanelScreenshotError.bitmapCaptureFailed
    }
    guard let pngData = bitmapRep.representation(using: .png, properties: [:]) else {
      throw VisualPanelScreenshotError.pngEncodingFailed
    }
    guard VisualPanelFileIO.hasValidPNGSignature(pngData) else {
      throw VisualPanelScreenshotError.invalidPNGSignature
    }
    guard maxBytes > 0, pngData.count <= maxBytes else {
      throw VisualPanelScreenshotError.sizeLimitExceeded(actual: pngData.count, limit: maxBytes)
    }

    try VisualPanelFileIO.writeAtomically(pngData, to: url, mode: 0o600)
    let sha256Hex = VisualPanelFileIO.sha256Hex(pngData)
    let nowMs = Int64((Date().timeIntervalSince1970 * 1000.0).rounded())
    return VisualPanelScreenshotReceipt(
      panelId: panelId,
      path: url.path,
      sha256Hex: sha256Hex,
      width: bitmapRep.pixelsWide,
      height: bitmapRep.pixelsHigh,
      byteSize: pngData.count,
      trustBadge: state.descriptor.trust.badgeText,
      visibility: state.visibility,
      crashed: state.crashed,
      capturedAtEpochMs: nowMs)
  }

  func apply(_ descriptor: VisualPanelDescriptor, clearCrash: Bool = false) {
    guard !isRetired else { return }
    // A new layout request wins. Refreshing the content or recalling a chip
    // must not undo a manual resize, move or snap.
    if descriptor.requestedBounds != state.descriptor.requestedBounds {
      followsPill = false
      detached = nil
      beforeExpand = nil
    }
    let hostChanged =
      descriptor.kind != state.descriptor.kind
      || descriptor.usesSPV1Surface != state.descriptor.usesSPV1Surface
      || (descriptor.dataPanel == nil) != (state.descriptor.dataPanel == nil)
      || (descriptor.evidenceView == nil) != (state.descriptor.evidenceView == nil)
    let credentialChanged = descriptor.privateContent != state.descriptor.privateContent
      || (state.descriptor.privateContent && descriptor.nonce != state.descriptor.nonce)
    let contentChanged =
      descriptor.url != state.descriptor.url
      || descriptor.evidence?.targetSha256 != state.descriptor.evidence?.targetSha256
      || descriptor.nonce != state.descriptor.nonce
      || descriptor.dataPanel != state.descriptor.dataPanel
      || descriptor.evidenceView != state.descriptor.evidenceView
      || descriptor.inlineHTML != state.descriptor.inlineHTML
      || descriptor.terminalText != state.descriptor.terminalText
      || descriptor.shmPath != state.descriptor.shmPath
    state.descriptor = descriptor
    state.revision += 1
    if clearCrash {
      state.crashed = false
      state.crashReason = nil
      crashBanner.dismiss()
    }
    if hostChanged || credentialChanged {
      tearDownContentViews()
      configureContentHost(for: descriptor)
    } else if contentChanged {
      configureContentHost(for: descriptor)
    }
    refreshHeader()
  }

  @discardableResult
  func invalidateIfTargetChanged(path: String, newSha256: String) -> Bool {
    guard !isRetired, state.invalidateIfTargetChanged(path: path, newSha256: newSha256) else {
      return false
    }
    refreshHeader()
    return true
  }

  func markCrashed(reason: String) {
    guard !isRetired else { return }
    state.crashed = true
    state.crashReason = reason
    crashBanner.show(reason: reason)
    layoutViews()
  }

  func recoverFromCrash() {
    guard !isRetired else { return }
    state.crashed = false
    state.crashReason = nil
    crashBanner.dismiss()
    if state.descriptor.usesSPV1Surface {
      spv1Reader?.reset()
      startFramePollingIfNeeded()
    } else if state.descriptor.kind == .glyph || state.descriptor.kind == .localApp {
      loadWebContent(state.descriptor)
    }
  }

  /// Permanently tears down content hosts and retires the panel.
  func retire() {
    guard !isRetired else { return }
    grip.cancelDrag()
    isRetired = true
    stopFramePolling()
    if let occlusionObserver { NotificationCenter.default.removeObserver(occlusionObserver) }
    occlusionObserver = nil
    spv1Reader = nil
    state.visibility = .minimized
    releaseFromWorkspace(float: false)
    window.orderOut(nil)
    tearDownContentViews()
    window.close()
    onRetire?(panelId)
  }

  private func tearDownContentViews() {
    stopFramePolling()
    spv1Reader = nil
    navigationGuard.nonce = nil
    navigationGuard.allowedOrigin = nil
    navigationGuard.allowInlineAboutBlank = false
    dataHost?.removeFromSuperview()
    dataHost = nil
    evidenceHost?.removeFromSuperview()
    evidenceHost = nil
    if let web = webView {
      web.configuration.userContentController.removeScriptMessageHandler(
        forName: InlinePanelIntent.name, contentWorld: InlinePanelIntent.world)
      navigationGuard.onControl = nil
      web.stopLoading()
      web.navigationDelegate = nil
      web.removeFromSuperview()
      webView = nil
    }
    if let surface = surfaceView {
      surface.clearSurface()
      surface.removeFromSuperview()
      surfaceView = nil
    }
    if let terminal = terminalScroll {
      terminal.removeFromSuperview()
      terminalScroll = nil
      terminalField = nil
    }
  }
}

// MARK: - Zero-Permission Panel Screenshot Capture & Atomic Storage

enum VisualPanelScreenshotError: Error, Equatable, Sendable {
  case privateContent
  case panelRetired(String)
  case panelNotFound(String)
  case emptyContentBounds
  case bitmapCaptureFailed
  case pngEncodingFailed
  case invalidPNGSignature
  case sizeLimitExceeded(actual: Int, limit: Int)
  case invalidDestinationPath
  case fileWriteFailed(String)
}

struct VisualPanelScreenshotReceipt: Codable, Equatable, Sendable {
  let panelId: String
  let path: String
  let sha256Hex: String
  let width: Int
  let height: Int
  let byteSize: Int
  let trustBadge: String
  let visibility: VisualPanelVisibility
  let crashed: Bool
  let capturedAtEpochMs: Int64

  enum CodingKeys: String, CodingKey {
    case panelId = "panel_id"
    case path
    case sha256Hex = "sha256_hex"
    case width
    case height
    case byteSize = "byte_size"
    case trustBadge = "trust_badge"
    case visibility
    case crashed
    case capturedAtEpochMs = "captured_at_epoch_ms"
  }
}

struct VisualPanelScreenshotIndex: Codable, Equatable, Sendable {
  static let schemaVersion = "synth.mac-pill-screenshots.v1"

  let schema: String
  let capturedAtEpochMs: Int64
  let focusedPanelId: String?
  let receipts: [VisualPanelScreenshotReceipt]

  enum CodingKeys: String, CodingKey {
    case schema
    case capturedAtEpochMs = "captured_at_epoch_ms"
    case focusedPanelId = "focused_panel_id"
    case receipts
  }
}

enum VisualPanelFileIO {
  static let pngSignature: [UInt8] = [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]

  static func hasValidPNGSignature(_ data: Data) -> Bool {
    guard data.count >= pngSignature.count else { return false }
    return data.prefix(pngSignature.count).elementsEqual(pngSignature)
  }

  static func sha256Hex(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
  }

  static func ensurePrivateDirectory(_ directory: URL) throws {
    guard directory.isFileURL, !directory.path.isEmpty else {
      throw VisualPanelScreenshotError.invalidDestinationPath
    }
    var linkStat = Darwin.stat()
    if directory.path.withCString({ Darwin.lstat($0, &linkStat) }) == 0 {
      let fileType = linkStat.st_mode & S_IFMT
      if fileType == S_IFLNK {
        throw VisualPanelScreenshotError.fileWriteFailed("symlink directory not allowed")
      }
      guard fileType == S_IFDIR else {
        throw VisualPanelScreenshotError.fileWriteFailed("destination parent is not a directory")
      }
      return
    }
    do {
      try FileManager.default.createDirectory(
        at: directory,
        withIntermediateDirectories: true,
        attributes: [.posixPermissions: 0o700])
    } catch {
      throw VisualPanelScreenshotError.fileWriteFailed(error.localizedDescription)
    }
  }

  /// Writes `data` atomically to `destination` with exact POSIX `mode` (default `0o600`),
  /// creating the temp sibling with `O_CREAT | O_EXCL | O_NOFOLLOW` so bytes are never world-readable.
  static func writeAtomically(_ data: Data, to destination: URL, mode: mode_t = 0o600) throws {
    guard destination.isFileURL, !destination.path.isEmpty, !destination.hasDirectoryPath else {
      throw VisualPanelScreenshotError.invalidDestinationPath
    }
    let directory = destination.deletingLastPathComponent()
    try ensurePrivateDirectory(directory)
    var dstStat = Darwin.stat()
    if destination.path.withCString({ Darwin.lstat($0, &dstStat) }) == 0 {
      let dstType = dstStat.st_mode & S_IFMT
      if dstType == S_IFLNK {
        throw VisualPanelScreenshotError.fileWriteFailed("symlink destination not allowed")
      }
      guard dstType == S_IFREG else {
        throw VisualPanelScreenshotError.fileWriteFailed("destination is not a regular file")
      }
    }

    let tempName = ".\(destination.lastPathComponent).tmp.\(UUID().uuidString)"
    let tempURL = directory.appendingPathComponent(tempName)
    let tempPath = tempURL.path
    let fd = tempPath.withCString { cPath in
      Darwin.open(cPath, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, mode)
    }
    guard fd >= 0 else {
      throw VisualPanelScreenshotError.fileWriteFailed(
        "open temp file failed (errno=\(errno))")
    }

    var closed = false
    func cleanupTemp() {
      if !closed {
        _ = Darwin.close(fd)
        closed = true
      }
      tempPath.withCString { _ = Darwin.unlink($0) }
    }

    guard Darwin.fchmod(fd, mode) == 0 else {
      let err = errno
      cleanupTemp()
      throw VisualPanelScreenshotError.fileWriteFailed("fchmod failed (errno=\(err))")
    }

    let writeResult: Int32 = data.withUnsafeBytes { rawBuffer in
      guard let base = rawBuffer.baseAddress else { return 0 }
      var remaining = rawBuffer.count
      var offset = 0
      while remaining > 0 {
        let written = Darwin.write(fd, base.advanced(by: offset), remaining)
        if written < 0 {
          if errno == EINTR { continue }
          return errno
        }
        offset += written
        remaining -= written
      }
      return 0
    }
    guard writeResult == 0 else {
      cleanupTemp()
      throw VisualPanelScreenshotError.fileWriteFailed("write failed (errno=\(writeResult))")
    }

    if Darwin.close(fd) != 0 {
      let err = errno
      closed = true
      cleanupTemp()
      throw VisualPanelScreenshotError.fileWriteFailed("close failed (errno=\(err))")
    }
    closed = true

    let renameCode = tempPath.withCString { src in
      destination.path.withCString { dst in
        Darwin.rename(src, dst)
      }
    }
    guard renameCode == 0 else {
      let err = errno
      cleanupTemp()
      throw VisualPanelScreenshotError.fileWriteFailed("rename failed (errno=\(err))")
    }
  }

  /// Maps any `panelId` into a traversal-proof filename stem while preventing collisions.
  static func safeFilenameStem(for panelId: String) -> String {
    var mapped = ""
    mapped.reserveCapacity(panelId.count)
    for scalar in panelId.unicodeScalars {
      let v = scalar.value
      let isAlphaNum =
        (v >= 0x30 && v <= 0x39)
        || (v >= 0x41 && v <= 0x5A)
        || (v >= 0x61 && v <= 0x7A)
      if isAlphaNum || scalar == "-" || scalar == "_" || scalar == "." {
        mapped.unicodeScalars.append(scalar)
      } else {
        mapped.append("_")
      }
    }
    while mapped.hasPrefix(".") {
      mapped.removeFirst()
    }
    let needsHash =
      mapped.isEmpty
      || mapped != panelId
      || mapped.contains("..")
      || mapped.utf8.count > 96
    let truncated = String(mapped.prefix(80))
    if !needsHash {
      return truncated
    }
    let prefix = truncated.isEmpty ? "panel" : truncated
    let suffix = sha256Hex(Data(panelId.utf8)).prefix(8)
    return "\(prefix)-\(suffix)"
  }
}

// MARK: - synth.mac-pill-surfaces.v1 Snapshot Schema

enum VisualPanelSnapshotError: Error, Equatable, Sendable {
  case invalidJSON(String)
  case unsupportedSchema(String)
  case invalidRevision(Int)
  case invalidSurfaceId
  case duplicateSurfaceId(String)
  case unsupportedKind(String)
  case unsupportedTrustState(String)
}

struct VisualPanelSyncSummary: Equatable, Sendable {
  let schema: String
  let revision: Int
  let registeredIds: [String]
  let updatedIds: [String]
  let shownIds: [String]
  let hiddenIds: [String]
  let retiredIds: [String]
  let staleIds: [String]
}

enum MacPillJSONValue: Decodable, Equatable, Sendable {
  case string(String)
  case int(Int)
  case double(Double)
  case bool(Bool)
  case array([MacPillJSONValue])
  case object([String: MacPillJSONValue])
  case null

  init(from decoder: Decoder) throws {
    let container = try decoder.singleValueContainer()
    if container.decodeNil() {
      self = .null
    } else if let b = try? container.decode(Bool.self) {
      self = .bool(b)
    } else if let i = try? container.decode(Int.self) {
      self = .int(i)
    } else if let d = try? container.decode(Double.self) {
      self = .double(d)
    } else if let s = try? container.decode(String.self) {
      self = .string(s)
    } else if let arr = try? container.decode([MacPillJSONValue].self) {
      self = .array(arr)
    } else if let obj = try? container.decode([String: MacPillJSONValue].self) {
      self = .object(obj)
    } else {
      throw DecodingError.dataCorruptedError(
        in: container, debugDescription: "Unsupported JSON value in MacPill payload")
    }
  }

  var stringValue: String? {
    if case .string(let s) = self { return s }
    return nil
  }

  var boolValue: Bool? {
    if case .bool(let b) = self { return b }
    return nil
  }

  var doubleValue: Double? {
    switch self {
    case .double(let d): return d
    case .int(let i): return Double(i)
    default: return nil
    }
  }
}

private struct MacPillSurfacesSnapshot: Decodable, Sendable {
  static let expectedSchema = "synth.mac-pill-surfaces.v1"

  let schema: String
  let revision: Int
  let adapterId: String?
  let chips: [MacPillChipEntry]
  let windows: [MacPillWindowEntry]
  let companionPanels: MacPillCompanionPanels?
  let pills: [PillItem]

  enum CodingKeys: String, CodingKey {
    case pills
    case schema
    case revision
    case adapterId = "adapter_id"
    case chips
    case windows
    case companionPanels = "companion_panels"
  }

  init(from decoder: Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    schema = try c.decode(String.self, forKey: .schema)
    revision = try c.decode(Int.self, forKey: .revision)
    adapterId = try c.decodeIfPresent(String.self, forKey: .adapterId)
    chips = try c.decode([MacPillChipEntry].self, forKey: .chips)
    windows = try c.decodeIfPresent([MacPillWindowEntry].self, forKey: .windows) ?? []
    companionPanels = try c.decodeIfPresent(MacPillCompanionPanels.self, forKey: .companionPanels)
    pills = try c.decodeIfPresent([PillItem].self, forKey: .pills) ?? []
  }
}

private struct MacPillChipEntry: Decodable, Sendable {
  let surfaceId: String
  let title: String
  let kind: String
  let role: String?
  let visibility: String
  let visibleOnPill: Bool?
  let dot: String?
  let badged: Bool?
  let badgeReason: String?
  let trustState: String
  let trustBadge: String?
  let stale: Bool?
  let invalidatedReason: String?
  let shortcutIndex: Int?
  let activeHost: String?
  let evidence: EvidenceContent?

  enum CodingKeys: String, CodingKey {
    case evidence = "evidence_view"
    case evidenceRefused = "evidence_refused"
    case surfaceId = "surface_id"
    case title
    case kind
    case role
    case visibility
    case visibleOnPill = "visible_on_pill"
    case dot
    case badged
    case badgeReason = "badge_reason"
    case trustState = "trust_state"
    case trustBadge = "trust_badge"
    case stale
    case invalidatedReason = "invalidated_reason"
    case shortcutIndex = "shortcut_index"
    case activeHost = "active_host"
  }

  init(from decoder: Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    surfaceId = try c.decode(String.self, forKey: .surfaceId)
    title = try c.decode(String.self, forKey: .title)
    kind = try c.decode(String.self, forKey: .kind)
    role = try c.decodeIfPresent(String.self, forKey: .role)
    visibility = try c.decode(String.self, forKey: .visibility)
    visibleOnPill = try c.decodeIfPresent(Bool.self, forKey: .visibleOnPill)
    dot = try c.decodeIfPresent(String.self, forKey: .dot)
    badged = try c.decodeIfPresent(Bool.self, forKey: .badged)
    badgeReason = try c.decodeIfPresent(String.self, forKey: .badgeReason)
    trustState = try c.decode(String.self, forKey: .trustState)
    trustBadge = try c.decodeIfPresent(String.self, forKey: .trustBadge)
    stale = try c.decodeIfPresent(Bool.self, forKey: .stale)
    invalidatedReason = try c.decodeIfPresent(String.self, forKey: .invalidatedReason)
    shortcutIndex = try c.decodeIfPresent(Int.self, forKey: .shortcutIndex)
    activeHost = try c.decodeIfPresent(String.self, forKey: .activeHost)
    evidence = try c.evidence(document: CodingKeys.evidence, refused: .evidenceRefused)
  }
}

private struct MacPillWindowHeader: Decodable, Sendable {
  let hostRendered: Bool?
  let title: String?
  let ownerRole: String?
  let kind: String?
  let trustState: String?
  let trustBadge: String?
  let stale: Bool?
  let invalidatedReason: String?
  let freshness: String?
  let controls: [String]?

  enum CodingKeys: String, CodingKey {
    case hostRendered = "host_rendered"
    case title
    case ownerRole = "owner_role"
    case kind
    case trustState = "trust_state"
    case trustBadge = "trust_badge"
    case stale
    case invalidatedReason = "invalidated_reason"
    case freshness
    case controls
  }
}

private struct MacPillWindowContent: Decodable, Sendable {
  let kind: String?
  let summary: String?
  let diagnostics: [String]?
  let payload: [String: MacPillJSONValue]?
  let localUrl: String?
  let shmPath: String?
  let command: [String]?
  let block: BlockField

  enum CodingKeys: String, CodingKey {
    case kind
    case summary
    case diagnostics
    case payload
    case localUrl = "local_url"
    case shmPath = "shm_path"
    case command
  }

  init(from decoder: Decoder) throws {
    let c = try decoder.container(keyedBy: CodingKeys.self)
    kind = try c.decodeIfPresent(String.self, forKey: .kind)
    summary = try c.decodeIfPresent(String.self, forKey: .summary)
    diagnostics = try c.decodeIfPresent([String].self, forKey: .diagnostics)
    payload = try c.decodeIfPresent([String: MacPillJSONValue].self, forKey: .payload)
    localUrl = try c.decodeIfPresent(String.self, forKey: .localUrl)
    shmPath = try c.decodeIfPresent(String.self, forKey: .shmPath)
    command = try c.decodeIfPresent([String].self, forKey: .command)
    block = try c.decodeIfPresent(BlockEnvelope.self, forKey: .payload)?.field ?? .absent
  }
}

private struct MacPillTargetDigest: Decodable, Sendable {
  let path: String
  let sha256: String
}

private struct MacPillEvidence: Decodable, Sendable {
  let runId: String?
  let cursor: String?
  let targets: [MacPillTargetDigest]?
  let sourceLabel: String?
  let targetPath: String?
  let targetSha256: String?

  enum CodingKeys: String, CodingKey {
    case runId = "run_id"
    case cursor
    case targets
    case sourceLabel = "source_label"
    case targetPath = "target_path"
    case targetSha256 = "target_sha256"
  }

  func toEvidenceRef() -> EvidenceRef? {
    if let first = targets?.first, !first.path.isEmpty, !first.sha256.isEmpty {
      return EvidenceRef(
        runId: runId ?? "", targetPath: first.path, targetSha256: first.sha256)
    }
    if let path = targetPath, !path.isEmpty, let sha = targetSha256, !sha.isEmpty {
      return EvidenceRef(runId: runId ?? "", targetPath: path, targetSha256: sha)
    }
    return nil
  }
}

private struct MacPillWindowEntry: Decodable, Sendable {
  let surfaceId: String
  let layout: String?
  let bounds: PanelBounds?
  let zOrder: Int?
  let pinned: Bool?
  let nonactivating: Bool?
  let canJoinAllSpaces: Bool?
  let header: MacPillWindowHeader?
  let content: MacPillWindowContent?
  let evidence: MacPillEvidence?
  let version: Int?

  enum CodingKeys: String, CodingKey {
    case surfaceId = "surface_id"
    case layout
    case bounds
    case zOrder = "z_order"
    case pinned
    case nonactivating
    case canJoinAllSpaces = "can_join_all_spaces"
    case header
    case content
    case evidence
    case version
  }
}

private struct MacPillCompanionBlock: Decodable, Sendable {
  let block: String
  let by: String?
  let pinned: Bool?
  let status: String?
  let visible: Bool?
}

private struct MacPillCompanionPanels: Decodable, Sendable {
  let blocks: [MacPillCompanionBlock]?
  let targets: [String]?
}

// MARK: - Visual Panel Multiplexer Controller

@MainActor
final class VisualPanelMux {
  var launchGrant: PanelLaunchGrant?
  let maxVisible: Int
  private var order: [String] = []
  private var panels: [String: VisualPanelWindow] = [:]
  private var visibleHistory: [String] = []
  private var suppressNotifications = false
  private var suppressUserActions = false
  private var batchingChipUpdates = false
  private(set) var focusedPanelId: String?
  private(set) var lastSnapshotRevision: Int?

  var onChange: (([PanelChipItem]) -> Void)?
  var onShortcutRequested: ((Int) -> Bool)?
  var onHideRequested: ((String) -> Void)?
  var onFocusRequested: ((String) -> Void)?
  var onRestartRequested: ((String) -> Void)?
  var onRetireRequested: ((String) -> Void)?
  var onViewIntentRequested: ((String, String) -> Void)?
  var onBlockCallRequested: ((String, String) throws -> Void)?
  var messageBox: ((String) -> MessagePlacement)? {
    didSet { for panel in panels.values { panel.messageBox = messageBox } }
  }

  /// False while the session's stream is down: no panel may then say that its rows are current.
  var confirmed = true {
    didSet {
      if confirmed != oldValue { panels.values.forEach { $0.refreshHeader(confirmed: confirmed) } }
      pills.confirmed = confirmed
    }
  }
  /// The panels that the person keeps small, and the lines that agents set.
  let pills = PanelPills()

  init(maxVisible: Int = 3) {
    self.maxVisible = max(1, maxVisible)
    pills.onClose = { [weak self] in self?.hidePill($0) }
  }

  /// The person makes PANEL small, in the main window's row or over other apps.
  func keepAsPill(_ panelId: String, floating: Bool) {
    guard let panel = panels[panelId], !panel.isRetired else { return }
    let face = panel.state.descriptor.pillFace
    let place = floating ? PillPlace.over(panel.window) : nil
    let previous = suppressUserActions
    suppressUserActions = true
    panel.hideWarm()
    suppressUserActions = previous
    pills.keep(panelId, as: face, at: place)
  }

  private func hidePill(_ panelId: String) {
    pills.drop(panelId)
    onHideRequested?(panelId)
  }

  weak var mainWindow: NSWindow?
  /// The part of the main window that panels may cover, on the screen.
  var mainRoom: () -> NSRect? = { nil }
  var registeredPanelIds: [String] { order }

  var visiblePanelIds: [String] {
    visibleHistory.filter { panels[$0]?.isVisible == true }
  }

  func panel(id: String) -> VisualPanelWindow? {
    panels[id]
  }

  var chipItems: [PanelChipItem] {
    order.compactMap { id in
      guard let panel = panels[id], !panel.isRetired else { return nil }
      let state = panel.state
      return PanelChipItem(
        panelId: id,
        title: state.descriptor.title,
        visible: panel.isVisible,
        active: panel.isVisible && focusedPanelId == id,
        crashed: state.crashed,
        stale: state.descriptor.trust == .staleInvalidated,
        unreadActivity: state.unreadActivity,
        evidence: state.descriptor.evidenceView)
    }
  }

  /// One request fetches the answers for every panel, so its failure concerns each one that waits.
  func blockAnswersMissing(_ failure: BlockFetchFailure) {
    for panel in panels.values { panel.blockModel?.answersMissing(failure) }
  }

  @discardableResult
  func register(_ descriptor: VisualPanelDescriptor) -> VisualPanelWindow {
    if let existing = panels[descriptor.panelId], !existing.isRetired {
      existing.apply(descriptor)
      notifyChange()
      return existing
    }
    let window = VisualPanelWindow(descriptor: descriptor)
    window.onContentIntent = { [weak self] id, detail in
      guard let self, !self.suppressNotifications, !self.suppressUserActions else { return }
      self.onViewIntentRequested?(id, detail)
    }
    window.onBlockCall = { [weak self] id, detail in
      guard let send = self?.onBlockCallRequested else { throw BlockCallRefusal.notConnected }
      try send(id, detail)
    }
    window.messageBox = messageBox
    window.onDockChanged = { [weak self] id, docked in
      guard let self else { return }
      if !self.suppressNotifications && !self.suppressUserActions {
        self.onViewIntentRequested?(id, docked ? "dock" : "float")
      }
      self.notifyChange()
    }
    window.onHideWarm = { [weak self] id in
      self?.handlePanelHiddenWarm(id)
    }
    window.onKeepAsPill = { [weak self] id, floating in
      self?.keepAsPill(id, floating: floating)
    }
    window.onRetire = { [weak self] id in
      self?.handlePanelRetired(id)
    }
    window.window.onUse = { [weak self] in
      self?.attend(descriptor.panelId)
    }
    window.onCrash = { [weak self] id in
      self?.markCrashed(id, reason: "The panel's web process ended")
    }
    window.onRestart = { [weak self] id in
      self?.restart(id)
    }
    window.window.onKeyEquivalent = { [weak self] event in
      guard let self, let index = PanelChipStrip.shortcutIndex(for: event) else { return false }
      if let handler = self.onShortcutRequested {
        return handler(index)
      }
      return self.toggleShortcut(index: index, orderWindow: false)
    }
    panels[descriptor.panelId] = window
    if !confirmed { window.refreshHeader(confirmed: false) }
    if !order.contains(descriptor.panelId) {
      order.append(descriptor.panelId)
    }
    notifyChange()
    return window
  }

  @discardableResult
  func show(
    _ panelId: String,
    beside anchor: NSWindow? = nil,
    area: NSRect? = nil,
    display: String? = nil,
    orderWindow: Bool = true,
    userInitiated: Bool = true
  ) -> Bool {
    guard let panel = panels[panelId], !panel.isRetired else { return false }
    if !panel.isVisible {
      while visiblePanelIds.count >= maxVisible {
        if let oldest = visibleHistory.first(where: { $0 != panelId && panels[$0]?.isVisible == true }) {
          let previousSuppress = suppressUserActions
          suppressUserActions = true
          panels[oldest]?.hideWarm()
          suppressUserActions = previousSuppress
          visibleHistory.removeAll { $0 == oldest }
        } else {
          break
        }
      }
    }
    visibleHistory.removeAll { $0 == panelId }
    visibleHistory.append(panelId)
    let slot = max(0, visibleHistory.count - 1)
    panel.show(
      beside: anchor, area: area, display: display, slotIndex: slot, others: frames(of: visibleHistory.dropLast()),
      orderWindow: orderWindow, userInitiated: userInitiated)
    if let anchor, anchor === mainWindow { standBesideMainWindow() }
    if userInitiated { focusedPanelId = panelId }
    if !suppressNotifications && !suppressUserActions {
      pills.drop(panelId)
      onFocusRequested?(panelId)
    }
    notifyChange()
    return true
  }

  @discardableResult
  func hide(_ panelId: String) -> Bool {
    guard let panel = panels[panelId], !panel.isRetired else { return false }
    let wasVisible = panel.isVisible
    panel.hideWarm()
    if !wasVisible {
      handlePanelHiddenWarm(panelId)
    }
    return true
  }

  @discardableResult
  func dock(_ panelId: String) -> Bool {
    guard let panel = panels[panelId], !panel.isRetired else { return false }
    let changed = !panel.state.docked
    panel.setDocked(true)
    if changed {
      if !suppressNotifications && !suppressUserActions {
        onViewIntentRequested?(panelId, "dock")
      }
      notifyChange()
    }
    return true
  }

  @discardableResult
  func float(_ panelId: String) -> Bool {
    guard let panel = panels[panelId], !panel.isRetired else { return false }
    let changed = panel.state.docked
    panel.setDocked(false)
    if changed {
      if !suppressNotifications && !suppressUserActions {
        onViewIntentRequested?(panelId, "float")
      }
      notifyChange()
    }
    return true
  }

  @discardableResult
  func toggleShortcut(
    index: Int,
    beside anchor: NSWindow? = nil,
    area: NSRect? = nil,
    display: String? = nil,
    orderWindow: Bool = true
  ) -> Bool {
    let live = chipItems
    guard (1...9).contains(index), live.indices.contains(index - 1) else { return false }
    return toggle(
      live[index - 1].panelId, beside: anchor, area: area, display: display,
      orderWindow: orderWindow)
  }

  @discardableResult
  func toggle(
    _ panelId: String,
    beside anchor: NSWindow? = nil,
    area: NSRect? = nil,
    display: String? = nil,
    orderWindow: Bool = true
  ) -> Bool {
    guard let panel = panels[panelId], !panel.isRetired else { return false }
    if panel.isVisible {
      if orderWindow && !panel.isEmbedded && !panel.window.occlusionState.contains(.visible) {
        return show(panelId, beside: anchor, area: area, display: display)
      }
      return hide(panelId)
    }
    return show(panelId, beside: anchor, area: area, display: display, orderWindow: orderWindow)
  }

  func hideAll() {
    let currentlyVisible = visiblePanelIds
    guard !currentlyVisible.isEmpty else { return }
    batchingChipUpdates = true
    defer { batchingChipUpdates = false }
    for id in currentlyVisible {
      panels[id]?.hideWarm()
    }
    visibleHistory.removeAll()
    focusedPanelId = nil
    batchingChipUpdates = false
    notifyChange()
  }

  @discardableResult
  func update(
    _ panelId: String,
    title: String? = nil,
    ownerRole: String? = nil,
    trust: VisualPanelTrust? = nil,
    evidence: EvidenceRef? = nil,
    url: URL? = nil,
    nonce: String? = nil,
    inlineHTML: String? = nil,
    terminalText: String? = nil,
    shmPath: String? = nil,
    clearCrash: Bool = false
  ) -> Bool {
    guard let panel = panels[panelId], !panel.isRetired else { return false }
    var next = panel.state.descriptor
    if let title { next.title = title }
    if let ownerRole { next.ownerRole = ownerRole }
    if let trust { next.trust = trust }
    if let evidence { next.evidence = evidence }
    if let url { next.url = url }
    if let nonce { next.nonce = nonce }
    if let inlineHTML { next.inlineHTML = inlineHTML }
    if let terminalText { next.terminalText = terminalText }
    if let shmPath { next.shmPath = shmPath }
    panel.apply(next, clearCrash: clearCrash)
    notifyChange()
    return true
  }

  @discardableResult
  func markCrashed(_ panelId: String, reason: String = "Panel process exited unexpectedly") -> Bool {
    guard let panel = panels[panelId], !panel.isRetired else { return false }
    panel.markCrashed(reason: reason)
    notifyChange()
    return true
  }

  @discardableResult
  func restart(_ panelId: String) -> Bool {
    guard let panel = panels[panelId], !panel.isRetired else { return false }
    panel.recoverFromCrash()
    onRestartRequested?(panelId)
    notifyChange()
    return true
  }

  @discardableResult
  func invalidateTarget(path: String, newSha256: String) -> [String] {
    var invalidated: [String] = []
    for id in order {
      guard let panel = panels[id], !panel.isRetired else { continue }
      if panel.invalidateIfTargetChanged(path: path, newSha256: newSha256) {
        invalidated.append(id)
      }
    }
    if !invalidated.isEmpty { notifyChange() }
    return invalidated
  }

  @discardableResult
  func retire(_ panelId: String) -> Bool {
    guard let panel = panels[panelId] else { return false }
    panel.retire()
    handlePanelRetired(panelId)
    return true
  }

  func sync(_ descriptors: [VisualPanelDescriptor]) {
    let incoming = Set(descriptors.map(\.panelId))
    for id in order where !incoming.contains(id) {
      _ = retire(id)
    }
    if descriptors.isEmpty { pills.publish([]) }
    order = descriptors.map(\.panelId)
    for descriptor in descriptors {
      _ = register(descriptor)
    }
    notifyChange()
  }

  func placeVisible(beside anchor: NSWindow) {
    guard anchor !== mainWindow else { return standBesideMainWindow() }
    let visible = visiblePanelIds
    for (slot, id) in visible.enumerated() {
      panels[id]?.place(beside: anchor, slotIndex: slot, others: frames(of: visible.prefix(slot)))
    }
  }

  /// Where the session's panels stand: beside the pill, or beside the main window while the pill is away.
  func home(pill: NSWindow) -> NSWindow {
    if !pill.isVisible, let main = mainWindow, main.isVisible, !main.isMiniaturized { return main }
    return pill
  }

  /// One column for all panels that the person did not place, so that none hides the bar or the message box.
  private func standBesideMainWindow() {
    guard let main = mainWindow, let screen = main.screen ?? NSScreen.main else { return }
    let area = screen.visibleFrame
    let column = visiblePanelIds.compactMap { panels[$0] }.filter { !$0.isEmbedded && !$0.placedByPerson }
    let places = PanelLayout.column(
      column.map { $0.wantedSize(in: area) }, beside: main.frame, room: mainRoom() ?? main.frame, in: area,
      title: VisualPanelWindow.headerHeight)
    for (panel, place) in zip(column, places) {
      panel.stand(at: place, beside: main, area: area, display: screen.stableName)
    }
  }

  /// Puts the panels on screen that the session opened while the pill was away. Those already there make room, unless
  /// the person placed them. Only what the person ASKED for may come up over another app, and none takes the keyboard.
  func presentWaiting(beside anchor: NSWindow, asked: Bool) {
    let visible = visiblePanelIds, besideMain = anchor === mainWindow
    let onScreen = { (id: String) in self.panels[id]?.window.isVisible == true }
    if besideMain { standBesideMainWindow() }
    for (slot, id) in visible.enumerated() {
      guard let panel = panels[id], !panel.isEmbedded else { continue }
      let waits = !onScreen(id)
      if !besideMain, waits || panel.window.frame.intersects(anchor.frame) {
        panel.place(beside: anchor, slotIndex: slot, others: frames(of: visible.filter { $0 != id && onScreen($0) }))
      }
      guard waits else { continue }
      if asked { panel.window.orderFrontRegardless() } else { panel.window.presentUpdate() }
    }
  }

  private func frames(of ids: some Sequence<String>) -> [NSRect] {
    ids.compactMap { panels[$0] }.filter { $0.isVisible && !$0.isEmbedded }.map(\.window.frame)
  }

  /// The person used this panel. It keeps their attention while they write elsewhere, until it goes away or they use another.
  func attend(_ panelId: String) {
    guard focusedPanelId != panelId, panels[panelId]?.isVisible == true else { return }
    focusedPanelId = panelId
    notifyChange()
  }

  /// The panels on screen, and which one the person looks at where that is known.
  var inView: PanelsInView? {
    let visible = order.compactMap { panels[$0] }.filter { $0.isVisible && !$0.isRetired }
      .map { PanelsInView.Name(id: $0.panelId, title: $0.state.descriptor.title) }
    if let used = visible.first(where: { $0.id == focusedPanelId }) { return .focused(used) }
    return visible.isEmpty ? nil : .visible(visible)
  }

  /// The one panel a prompt is about: the one the person used last, or the only one. Among several it is not guessed.
  func activeContext() -> VisualPanelContext? {
    guard let names = inView?.panels, names.count == 1, let id = names.first?.id, let panel = panels[id] else { return nil }
    let descriptor = panel.state.descriptor
    return VisualPanelContext(
      panelId: descriptor.panelId,
      title: descriptor.title,
      targetPath: descriptor.evidence?.targetPath,
      targetSha256: descriptor.evidence?.targetSha256,
      trust: descriptor.trust)
  }

  /// Captures a single panel's live PNG screenshot into `directory/<safePanelId>.png`
  /// using zero-permission in-process AppKit rendering.
  func captureScreenshot(
    panelId: String,
    directory: URL
  ) throws -> VisualPanelScreenshotReceipt {
    guard let panel = panels[panelId] else {
      throw VisualPanelScreenshotError.panelNotFound(panelId)
    }
    guard !panel.isRetired else {
      throw VisualPanelScreenshotError.panelRetired(panelId)
    }
    try VisualPanelFileIO.ensurePrivateDirectory(directory)
    let filename = "\(VisualPanelFileIO.safeFilenameStem(for: panelId)).png"
    let destination = directory.appendingPathComponent(filename)
    return try panel.captureScreenshotPNG(to: destination)
  }

  /// Captures PNG screenshots for all live panels into `directory` and writes `index.json`
  /// so the Synth Code daemon / MCP `panel_screenshot` can inspect live Mac Pill panel status.
  func captureAllStatusReceipts(
    directory: URL,
    includeHiddenWarm: Bool = true,
    writeIndex: Bool = true
  ) throws -> [VisualPanelScreenshotReceipt] {
    try VisualPanelFileIO.ensurePrivateDirectory(directory)
    var receipts: [VisualPanelScreenshotReceipt] = []
    for id in order {
      guard let panel = panels[id], !panel.isRetired else { continue }
      if !includeHiddenWarm && !panel.isVisible { continue }
      if panel.state.descriptor.privateContent { continue }
      receipts.append(try captureScreenshot(panelId: id, directory: directory))
    }
    if writeIndex {
      let indexURL = directory.appendingPathComponent("index.json")
      _ = try writeScreenshotIndexJSON(receipts, to: indexURL)
    }
    return receipts
  }

  /// Atomically writes a `synth.mac-pill-screenshots.v1` JSON index file (`0o600`) for `receipts`.
  @discardableResult
  func writeScreenshotIndexJSON(
    _ receipts: [VisualPanelScreenshotReceipt],
    to url: URL
  ) throws -> VisualPanelScreenshotIndex {
    let nowMs = Int64((Date().timeIntervalSince1970 * 1000.0).rounded())
    let index = VisualPanelScreenshotIndex(
      schema: VisualPanelScreenshotIndex.schemaVersion,
      capturedAtEpochMs: nowMs,
      focusedPanelId: activeContext()?.panelId,
      receipts: receipts)
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
    let encoded: Data
    do {
      encoded = try encoder.encode(index)
    } catch {
      throw VisualPanelScreenshotError.fileWriteFailed(error.localizedDescription)
    }
    try VisualPanelFileIO.writeAtomically(encoded, to: url, mode: 0o600)
    return index
  }

  /// Captures all live panels into `directory` (defaulting to `url`'s parent directory) and writes
  /// the `synth.mac-pill-screenshots.v1` index JSON to `url`.
  @discardableResult
  func writeScreenshotIndexJSON(
    to url: URL,
    directory: URL? = nil,
    includeHiddenWarm: Bool = true
  ) throws -> VisualPanelScreenshotIndex {
    let targetDir = directory ?? url.deletingLastPathComponent()
    let receipts = try captureAllStatusReceipts(
      directory: targetDir, includeHiddenWarm: includeHiddenWarm, writeIndex: false)
    return try writeScreenshotIndexJSON(receipts, to: url)
  }

  /// Ingests a canonical `synth.mac-pill-surfaces.v1` JSON projection emitted by `MacPillHostAdapter`,
  /// reconciling panel registrations, updates, trust/stale states, visibility, and retirements,
  /// and firing a single atomic `PanelChipStrip` update on completion.
  @discardableResult
  func applySurfaceGraphSnapshot(
    data: Data,
    session: String? = nil,
    beside anchor: NSWindow? = nil,
    area: NSRect? = nil,
    display: String? = nil,
    orderWindow: Bool = true
  ) throws -> VisualPanelSyncSummary {
    let snapshot: MacPillSurfacesSnapshot
    do {
      snapshot = try JSONDecoder().decode(MacPillSurfacesSnapshot.self, from: data)
    } catch {
      throw VisualPanelSnapshotError.invalidJSON(error.localizedDescription)
    }
    guard snapshot.schema == MacPillSurfacesSnapshot.expectedSchema else {
      throw VisualPanelSnapshotError.unsupportedSchema(snapshot.schema)
    }
    guard snapshot.revision >= 0 else {
      throw VisualPanelSnapshotError.invalidRevision(snapshot.revision)
    }

    var seenIds: Set<String> = []
    for chip in snapshot.chips {
      let trimmed = chip.surfaceId.trimmingCharacters(in: .whitespacesAndNewlines)
      guard !trimmed.isEmpty else {
        throw VisualPanelSnapshotError.invalidSurfaceId
      }
      if !seenIds.insert(chip.surfaceId).inserted {
        throw VisualPanelSnapshotError.duplicateSurfaceId(chip.surfaceId)
      }
    }

    var windowsById: [String: MacPillWindowEntry] = [:]
    for win in snapshot.windows {
      windowsById[win.surfaceId] = win
    }
    var companionById: [String: MacPillCompanionBlock] = [:]
    for block in snapshot.companionPanels?.blocks ?? [] {
      companionById[block.block] = block
    }

    // Validate all incoming live chips up front before mutating live state.
    struct ResolvedSurface {
      let chip: MacPillChipEntry
      let window: MacPillWindowEntry?
      let companion: MacPillCompanionBlock?
      let descriptor: VisualPanelDescriptor
      let shouldBeVisible: Bool
      let pinned: Bool?
      let badged: Bool
    }

    var resolvedLive: [ResolvedSurface] = []
    var explicitlyRetired: Set<String> = []

    for chip in snapshot.chips {
      if chip.visibility == "retired" {
        explicitlyRetired.insert(chip.surfaceId)
        continue
      }
      let win = windowsById[chip.surfaceId]
      let companion = companionById[chip.surfaceId]
      let existing = panels[chip.surfaceId]?.state.descriptor

      let rawKind = win?.header?.kind ?? win?.content?.kind ?? chip.kind
      guard let kind = VisualPanelKind(rawValue: rawKind) else {
        throw VisualPanelSnapshotError.unsupportedKind(rawKind)
      }
      let rawTrust = win?.header?.trustState ?? chip.trustState
      guard let baseTrust = VisualPanelTrust(rawValue: rawTrust) else {
        throw VisualPanelSnapshotError.unsupportedTrustState(rawTrust)
      }
      let isStale =
        (win?.header?.stale ?? false)
        || (chip.stale ?? false)
        || (win?.header?.freshness == "stale")
        || baseTrust == .staleInvalidated
      let effectiveTrust: VisualPanelTrust = isStale ? .staleInvalidated : baseTrust

      let title = win?.header?.title ?? chip.title
      let ownerRole =
        win?.header?.ownerRole
        ?? companion?.by
        ?? existing?.ownerRole
        ?? chip.role
        ?? ""

      let evidence: EvidenceRef?
      if let win {
        evidence = win.evidence?.toEvidenceRef()
      } else {
        evidence = existing?.evidence
      }

      let url: URL?
      let nonce: String?
      let inlineHTML: String?
      let terminalText: String?
      let shmPath: String?
      let preferredSize: CGSize

      if let win {
        let payload = win.content?.payload
        if let rawURL = win.content?.localUrl, !rawURL.isEmpty {
          url = URL(string: rawURL)
        } else {
          url = nil
        }
        if launchGrant?.panel == chip.surfaceId {
          // Never substitute an on-disk credential for a private launch.
          nonce = launchGrant?.authorize(
            id: chip.surfaceId, kind: kind, ownerRole: ownerRole, evidence: evidence,
            url: url, trust: effectiveTrust)
        } else {
          // Legacy local apps may supply their own capability. A URL replacement
          // cannot inherit a previous app's credential.
          nonce = effectiveTrust == .staleInvalidated ? nil
            : payload?["nonce"]?.stringValue ?? payload?["panel_nonce"]?.stringValue
        }
        let rawShm =
          win.content?.shmPath
          ?? payload?["shm_path"]?.stringValue
          ?? existing?.shmPath
        let trimmedShm = rawShm?.trimmingCharacters(in: .whitespacesAndNewlines)
        shmPath = (trimmedShm?.isEmpty == false) ? trimmedShm : nil
        if let explicitHTML =
          payload?["inline_html"]?.stringValue ?? payload?["html"]?.stringValue
        {
          inlineHTML = explicitHTML
        } else if kind == .glyph && url == nil && shmPath == nil {
          var diagnostics = win.content?.diagnostics ?? []
          diagnostics.append(contentsOf: Self.extractGradeDiagnostics(from: payload))
          inlineHTML = Self.synthesizeGlyphHTML(
            title: title,
            summary: win.content?.summary,
            diagnostics: diagnostics)
        } else {
          inlineHTML = nil
        }
        if let explicitTerm =
          payload?["terminal_text"]?.stringValue ?? payload?["text"]?.stringValue
        {
          terminalText = explicitTerm
        } else if kind == .terminal {
          terminalText = Self.synthesizeTerminalText(
            summary: win.content?.summary,
            diagnostics: win.content?.diagnostics ?? [],
            command: win.content?.command ?? [])
        } else {
          terminalText = nil
        }
        let prefW = payload?["preferred_width"]?.doubleValue
        let prefH = payload?["preferred_height"]?.doubleValue
        if let w = prefW, let h = prefH, w >= 200, h >= 160 {
          preferredSize = CGSize(width: w, height: h)
        } else {
          preferredSize = existing?.preferredSize ?? CGSize(width: 520, height: 380)
        }
      } else {
        url = existing?.url
        if launchGrant?.panel == chip.surfaceId {
          nonce = launchGrant?.authorize(
            id: chip.surfaceId, kind: kind, ownerRole: ownerRole, evidence: evidence,
            url: url, trust: effectiveTrust)
        } else {
          nonce = effectiveTrust == .staleInvalidated ? nil : existing?.nonce
        }
        inlineHTML = existing?.inlineHTML
        terminalText = existing?.terminalText
        shmPath = existing?.shmPath
        preferredSize = existing?.preferredSize ?? CGSize(width: 520, height: 380)
      }

      var descriptor = VisualPanelDescriptor(
        panelId: chip.surfaceId,
        title: title,
        ownerRole: ownerRole,
        kind: kind,
        trust: effectiveTrust,
        evidence: evidence,
        url: url,
        nonce: nonce,
        inlineHTML: inlineHTML,
        terminalText: terminalText,
        shmPath: shmPath,
        preferredSize: preferredSize)
      descriptor.privateContent = launchGrant?.panel == chip.surfaceId
      descriptor.evidenceView = chip.evidence?.shown(in: session)
      if kind == .localApp, ownerRole == "core", url == nil, !descriptor.privateContent {
        if let win {
          descriptor.dataPanel = NativePanelContent(
            payload: win.content?.payload, block: win.content?.block ?? .absent)
        } else {
          descriptor.dataPanel = existing?.dataPanel
        }
      }
      if let win {
        descriptor.requestedBounds = win.layout == "floating" ? win.bounds : nil
      } else {
        descriptor.requestedBounds = existing?.requestedBounds
      }

      let shouldBeVisible = chip.visibleOnPill ?? (chip.visibility == "visible")
      let pinned = win?.pinned ?? companion?.pinned
      resolvedLive.append(
        ResolvedSurface(
          chip: chip,
          window: win,
          companion: companion,
          descriptor: descriptor,
          shouldBeVisible: shouldBeVisible,
          pinned: pinned,
          badged: chip.badged ?? false))
    }

    // Apply all mutations inside a single atomic notification batch.
    suppressNotifications = true
    defer { suppressNotifications = false }

    let incomingLiveIds = Set(resolvedLive.map(\.descriptor.panelId))
    var retiredIds: [String] = []
    for existingId in order {
      if !incomingLiveIds.contains(existingId) || explicitlyRetired.contains(existingId) {
        if retire(existingId) {
          retiredIds.append(existingId)
        }
      }
    }

    order = resolvedLive.map(\.descriptor.panelId)

    var registeredIds: [String] = []
    var updatedIds: [String] = []
    var desiredVisibleIds: [String] = []

    for item in resolvedLive {
      let id = item.descriptor.panelId
      if let existing = panels[id], !existing.isRetired {
        if existing.state.descriptor != item.descriptor {
          existing.apply(item.descriptor)
          updatedIds.append(id)
        }
        if let pinned = item.pinned {
          existing.setDocked(pinned)
        }
      } else {
        let created = register(item.descriptor)
        if let pinned = item.pinned {
          created.setDocked(pinned)
        }
        registeredIds.append(id)
      }

      if item.shouldBeVisible {
        desiredVisibleIds.append(id)
      } else {
        if panels[id]?.isVisible == true {
          _ = hide(id)
        }
        panels[id]?.setUnreadActivity(item.badged)
      }
    }

    for id in desiredVisibleIds {
      _ = show(
        id, beside: anchor, area: area, display: display,
        orderWindow: orderWindow, userInitiated: false)
    }

    lastSnapshotRevision = snapshot.revision
    pills.publish(snapshot.pills)

    var shownIds: [String] = []
    var hiddenIds: [String] = []
    var staleIds: [String] = []
    for id in order {
      guard let panel = panels[id], !panel.isRetired else { continue }
      if panel.isVisible {
        shownIds.append(id)
      } else {
        hiddenIds.append(id)
      }
      if panel.state.descriptor.trust == .staleInvalidated {
        staleIds.append(id)
      }
    }

    suppressNotifications = false
    notifyChange()

    return VisualPanelSyncSummary(
      schema: snapshot.schema,
      revision: snapshot.revision,
      registeredIds: registeredIds,
      updatedIds: updatedIds,
      shownIds: shownIds,
      hiddenIds: hiddenIds,
      retiredIds: retiredIds,
      staleIds: staleIds)
  }

  private static func escapeHTML(_ text: String) -> String {
    var escaped = text
    escaped = escaped.replacingOccurrences(of: "&", with: "&amp;")
    escaped = escaped.replacingOccurrences(of: "<", with: "&lt;")
    escaped = escaped.replacingOccurrences(of: ">", with: "&gt;")
    escaped = escaped.replacingOccurrences(of: "\"", with: "&quot;")
    escaped = escaped.replacingOccurrences(of: "'", with: "&#39;")
    return escaped
  }

  private static func extractGradeDiagnostics(
    from payload: [String: MacPillJSONValue]?
  ) -> [String] {
    guard let payload else { return [] }
    let items: [MacPillJSONValue]
    if case .array(let grades) = payload["grades"] {
      items = grades
    } else if case .array(let rows) = payload["rows"] {
      items = rows
    } else {
      return []
    }
    var lines: [String] = []
    for item in items.prefix(24) {
      guard case .object(let fields) = item else { continue }
      let label =
        fields["label"]?.stringValue
        ?? fields["candidate"]?.stringValue
        ?? fields["command"]?.stringValue
        ?? fields["id"]?.stringValue
        ?? ""
      guard !label.isEmpty else { continue }
      let status = (
        fields["status"]?.stringValue
        ?? fields["outcome"]?.stringValue
        ?? fields["measurement"]?.stringValue
        ?? fields["grade_kind"]?.stringValue
        ?? ""
      )
      let exitCode = fields["exit_status"]?.doubleValue ?? fields["exit_code"]?.doubleValue
      let errorText = fields["error"]?.stringValue
      let valueText: String
      if let num = fields["value"]?.doubleValue, num.isFinite {
        valueText = num.rounded() == num ? String(Int64(num)) : String(num)
      } else if let str = fields["value"]?.stringValue, !str.isEmpty {
        valueText = str
      } else if let err = errorText, !err.isEmpty {
        valueText = "Failed · \(err)"
      } else if let code = exitCode, code.isFinite, code != 0 {
        valueText = "Failed (exit \(Int64(code.rounded())))"
      } else if !status.isEmpty {
        valueText = humanLabel(status)
      } else {
        continue
      }
      let extra: String
      if let code = exitCode, code.isFinite, code != 0, !valueText.lowercased().contains("exit") {
        extra = " · exit \(Int64(code.rounded()))"
      } else if !status.isEmpty,
        !valueText.lowercased().contains(status.lowercased().replacingOccurrences(of: "_", with: " "))
      {
        extra = " · \(humanLabel(status))"
      } else {
        extra = ""
      }
      lines.append("\(label): \(valueText)\(extra)")
    }
    return lines
  }

  private static func synthesizeGlyphHTML(
    title: String,
    summary: String?,
    diagnostics: [String]
  ) -> String {
    var parts: [String] = ["<h3>\(escapeHTML(title))</h3>"]
    if let summary, !summary.isEmpty {
      parts.append("<p>\(escapeHTML(summary))</p>")
    }
    if !diagnostics.isEmpty {
      let items = diagnostics.map { "<li>\(escapeHTML($0))</li>" }.joined()
      parts.append("<ul>\(items)</ul>")
    }
    return parts.joined(separator: "\n")
  }

  private static func synthesizeTerminalText(
    summary: String?,
    diagnostics: [String],
    command: [String]
  ) -> String {
    var lines: [String] = []
    if !command.isEmpty {
      lines.append("$ \(command.joined(separator: " "))")
    }
    if let summary, !summary.isEmpty {
      lines.append(summary)
    }
    lines.append(contentsOf: diagnostics)
    return lines.joined(separator: "\n")
  }

  private func handlePanelHiddenWarm(_ panelId: String) {
    let wasTracked = visibleHistory.contains(panelId) || focusedPanelId == panelId
    visibleHistory.removeAll { $0 == panelId }
    if focusedPanelId == panelId { focusedPanelId = nil }
    if wasTracked && !suppressNotifications && !suppressUserActions {
      onHideRequested?(panelId)
    }
    notifyChange()
  }

  private func handlePanelRetired(_ panelId: String) {
    if launchGrant?.panel == panelId { launchGrant = nil }
    let removed = panels.removeValue(forKey: panelId) != nil
    order.removeAll { $0 == panelId }
    visibleHistory.removeAll { $0 == panelId }
    if focusedPanelId == panelId { focusedPanelId = nil }
    if removed {
      if !suppressNotifications && !suppressUserActions {
        onRetireRequested?(panelId)
      }
      notifyChange()
    }
  }

  private func notifyChange() {
    guard !suppressNotifications && !batchingChipUpdates else { return }
    onChange?(chipItems)
  }
}
