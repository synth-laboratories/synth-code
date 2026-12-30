import Darwin
import Foundation

enum CliSource: String, Equatable, Sendable {
  case override = "override", bundled = "bundled", managed = "managed", pathLookup = "path"
}

struct CliResolution: Equatable, Sendable {
  let source: CliSource
  let path: String
}

enum CliInstallState: Equatable, Sendable {
  case installed(CliResolution)
  case missing

  var statusLabel: String {
    switch self {
    case .installed: return "CLI installed"
    case .missing: return "CLI missing"
    }
  }
  var actionLabel: String { "Install CLI" }
  var isManaged: Bool {
    if case .installed(let resolved) = self { return resolved.source == .managed }
    return false
  }
}

struct CliInstallResult: Equatable, Sendable {
  let destination: String
  let target: String
  let alreadyCurrent: Bool
}

enum CliBootstrapError: LocalizedError, Equatable, Sendable {
  case invalidSourcePath, sourceUnavailable, destinationIsDirectory, installFailed(Int32)

  var errorDescription: String? {
    switch self {
    case .invalidSourcePath: return "Invalid CLI path"
    case .sourceUnavailable: return "CLI missing"
    case .destinationIsDirectory: return "Install target conflict"
    case .installFailed(let code): return "CLI install failed (\(code))"
    }
  }
}

enum CliBootstrap {
  static let executableName = "synth-code"
  static let overrideEnvKey = "SYNTH_CODE_CLI"
  static let bundledRelativePath = "Contents/Resources/cli/synth-code"
  static let standardSearchDirectories = ["/opt/homebrew/bin", "/usr/local/bin"]

  static func managedTargetURL(homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser) -> URL {
    homeDirectory.appendingPathComponent(".local/bin/\(executableName)", isDirectory: false)
  }

  static func bundledURL(bundleURL: URL = Bundle.main.bundleURL) -> URL {
    bundleURL.appendingPathComponent(bundledRelativePath, isDirectory: false)
  }

  private static func isValidExecutable(at path: String, fileManager: FileManager) -> Bool {
    guard path.hasPrefix("/") else { return false }
    var isDir: ObjCBool = false
    return fileManager.fileExists(atPath: path, isDirectory: &isDir) && !isDir.boolValue
      && fileManager.isExecutableFile(atPath: path)
  }

  private static func lookupInPath(
    homeDirectory: URL, environment: [String: String], excluding: String, fileManager: FileManager
  ) -> CliResolution? {
    let localBin = homeDirectory.appendingPathComponent(".local/bin", isDirectory: true).path
    var dirs = standardSearchDirectories + [localBin]
    if let pathEnv = environment["PATH"] {
      for entry in pathEnv.split(separator: ":").map(String.init) where entry.hasPrefix("/") && !dirs.contains(entry) {
        dirs.append(entry)
      }
    }
    var seen = Set<String>()
    for dir in dirs {
      let norm = URL(fileURLWithPath: dir, isDirectory: true).standardizedFileURL.path
      guard seen.insert(norm).inserted else { continue }
      let candidate = URL(fileURLWithPath: norm, isDirectory: true)
        .appendingPathComponent(executableName, isDirectory: false).standardizedFileURL.path
      if candidate != excluding && isValidExecutable(at: candidate, fileManager: fileManager) {
        return CliResolution(source: .pathLookup, path: candidate)
      }
    }
    return nil
  }

  /// Priority: explicit override -> bundled Contents/Resources/cli/synth-code
  /// -> managed ~/.local/bin/synth-code -> PATH (/opt/homebrew/bin, /usr/local/bin, ~/.local/bin, PATH).
  static func resolve(
    overridePath: String? = nil, bundleURL: URL = Bundle.main.bundleURL,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
    environment: [String: String] = ProcessInfo.processInfo.environment, fileManager: FileManager = .default
  ) -> CliResolution? {
    if let candidate = (overridePath ?? environment[overrideEnvKey])?.trimmingCharacters(in: .whitespacesAndNewlines),
      !candidate.isEmpty, isValidExecutable(at: candidate, fileManager: fileManager) {
      return CliResolution(source: .override, path: candidate)
    }
    let bundled = bundledURL(bundleURL: bundleURL).path
    if isValidExecutable(at: bundled, fileManager: fileManager) { return CliResolution(source: .bundled, path: bundled) }
    let managed = managedTargetURL(homeDirectory: homeDirectory).standardizedFileURL.path
    if isValidExecutable(at: managed, fileManager: fileManager) { return CliResolution(source: .managed, path: managed) }
    return lookupInPath(homeDirectory: homeDirectory, environment: environment, excluding: managed, fileManager: fileManager)
  }

  static func status(
    overridePath: String? = nil, bundleURL: URL = Bundle.main.bundleURL,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
    environment: [String: String] = ProcessInfo.processInfo.environment, fileManager: FileManager = .default
  ) -> CliInstallState {
    resolve(overridePath: overridePath, bundleURL: bundleURL, homeDirectory: homeDirectory, environment: environment, fileManager: fileManager)
      .map(CliInstallState.installed) ?? .missing
  }

  static func installSource(
    overridePath: String? = nil, bundleURL: URL = Bundle.main.bundleURL,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
    environment: [String: String] = ProcessInfo.processInfo.environment, fileManager: FileManager = .default
  ) -> CliResolution? {
    if let resolved = resolve(overridePath: overridePath, bundleURL: bundleURL, homeDirectory: homeDirectory, environment: environment, fileManager: fileManager),
      resolved.source != .managed {
      return resolved
    }
    let managed = managedTargetURL(homeDirectory: homeDirectory).standardizedFileURL.path
    return lookupInPath(homeDirectory: homeDirectory, environment: environment, excluding: managed, fileManager: fileManager)
  }

  /// Atomically links `sourcePath` at `~/.local/bin/synth-code` via temp symlink + POSIX `rename`.
  static func installCLI(
    sourcePath: String,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
    fileManager: FileManager = .default
  ) throws -> CliInstallResult {
    let trimmed = sourcePath.trimmingCharacters(in: .whitespacesAndNewlines)
    guard trimmed.hasPrefix("/") else { throw CliBootstrapError.invalidSourcePath }
    guard isValidExecutable(at: trimmed, fileManager: fileManager) else { throw CliBootstrapError.sourceUnavailable }
    let canonicalSource = URL(fileURLWithPath: trimmed).resolvingSymlinksInPath().path
    let destination = managedTargetURL(homeDirectory: homeDirectory)
    let binDir = destination.deletingLastPathComponent()
    try fileManager.createDirectory(at: binDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o755])

    var isDir: ObjCBool = false
    if fileManager.fileExists(atPath: destination.path, isDirectory: &isDir) {
      if isDir.boolValue { throw CliBootstrapError.destinationIsDirectory }
      if destination.resolvingSymlinksInPath().path == canonicalSource {
        return CliInstallResult(destination: destination.path, target: canonicalSource, alreadyCurrent: true)
      }
    }

    let staged = binDir.appendingPathComponent(".\(executableName).tmp.\(UUID().uuidString)")
    try fileManager.createSymbolicLink(atPath: staged.path, withDestinationPath: canonicalSource)
    if Darwin.rename(staged.path, destination.path) != 0 {
      let code = errno
      try? fileManager.removeItem(atPath: staged.path)
      throw CliBootstrapError.installFailed(code)
    }
    return CliInstallResult(destination: destination.path, target: canonicalSource, alreadyCurrent: false)
  }
}

/// How one run of the client's `--version` ended. The client inside the app installs itself on its first run.
enum ClientCheck: Equatable, Sendable {
  case ready
  case needsUV
  /// The last error the client wrote: uv may add a hint after its own, so a line that says "error:" goes before the last one.
  case failed(String?)

  /// The exit code (EX_UNAVAILABLE) of the client inside the app when it cannot find uv.
  static let withoutUV: Int32 = 69
  static let shownCharacters = 300

  init(status: Int32, errors: String) {
    switch status {
    case 0: self = .ready
    case Self.withoutUV: self = .needsUV
    default:
      let lines = errors.split(whereSeparator: \.isNewline).map { line in
        String(String.UnicodeScalarView(line.unicodeScalars.filter { !CharacterSet.controlCharacters.contains($0) }))
          .trimmingCharacters(in: .whitespaces)
      }
      let last = lines.last { $0.hasPrefix("error:") } ?? lines.last { !$0.isEmpty }
      self = .failed(last.map { String($0.prefix(Self.shownCharacters)) })
    }
  }

  /// Runs the client once, without a time limit: a first run may download for minutes, and ending it would lose that work.
  /// The errors go to a file, so a client that writes much never waits for a reader.
  static func start(
    _ client: URL, environment: [String: String], done: @escaping @Sendable (ClientCheck) -> Void
  ) throws -> Process {
    let errors = FileManager.default.temporaryDirectory.appendingPathComponent("synth-code-check-\(UUID().uuidString)")
    guard FileManager.default.createFile(atPath: errors.path, contents: nil, attributes: [.posixPermissions: 0o600]) else {
      throw CocoaError(.fileWriteUnknown)
    }
    let process = Process()
    process.executableURL = client
    process.arguments = ["--version"]
    process.environment = environment
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = FileHandle.nullDevice
    do {
      let handle = try FileHandle(forWritingTo: errors)
      process.standardError = handle
      process.terminationHandler = { ended in
        let said = tail(of: errors)
        try? FileManager.default.removeItem(at: errors)
        // A signal is no exit code: 69 as a signal's number does not mean that uv is missing.
        let status = ended.terminationReason == .exit ? ended.terminationStatus : -1
        done(ClientCheck(status: status, errors: said))
      }
      try process.run()
      try? handle.close()
    } catch {
      try? FileManager.default.removeItem(at: errors)
      throw error
    }
    return process
  }

  private static func tail(of file: URL) -> String {
    guard let handle = try? FileHandle(forReadingFrom: file) else { return "" }
    defer { try? handle.close() }
    let end = (try? handle.seekToEnd()) ?? 0
    try? handle.seek(toOffset: end > 8192 ? end - 8192 : 0)
    return String(decoding: (try? handle.readToEnd()) ?? Data(), as: UTF8.self)
  }
}

struct SemanticVersion: Comparable, Equatable, Sendable {
  let major: Int, minor: Int, patch: Int
  let prerelease: String?

  init?(_ raw: String) {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty, trimmed.utf8.count <= 64 else { return nil }
    let withoutBuild = String(trimmed.split(separator: "+", maxSplits: 1)[0])
    var corePart = withoutBuild
    var suffix: String?
    if let dash = withoutBuild.firstIndex(of: "-") {
      corePart = String(withoutBuild[..<dash])
      let rest = String(withoutBuild[withoutBuild.index(after: dash)...])
      guard !rest.isEmpty else { return nil }
      suffix = rest
    } else if let devRange = withoutBuild.range(of: ".dev") {
      corePart = String(withoutBuild[..<devRange.lowerBound])
      suffix = String(withoutBuild[withoutBuild.index(after: devRange.lowerBound)...])
    }
    let parts = corePart.split(separator: ".", omittingEmptySubsequences: false)
    guard (2...3).contains(parts.count), let maj = Int(parts[0]), maj >= 0, let min = Int(parts[1]), min >= 0
    else { return nil }
    let pat = parts.count == 3 ? Int(parts[2]) : 0
    guard let resolvedPatch = pat, resolvedPatch >= 0 else { return nil }
    (major, minor, patch, prerelease) = (maj, min, resolvedPatch, suffix)
  }

  private static func comparePrerelease(_ lhs: String, _ rhs: String) -> Bool {
    let lhsParts = lhs.split(separator: ".", omittingEmptySubsequences: false)
    let rhsParts = rhs.split(separator: ".", omittingEmptySubsequences: false)
    func tokens(_ part: Substring) -> [(Bool, Substring)] {
      var out: [(Bool, Substring)] = []
      var i = part.startIndex
      while i < part.endIndex {
        let num = part[i].isASCII && part[i].isNumber
        var j = part.index(after: i)
        while j < part.endIndex, (part[j].isASCII && part[j].isNumber) == num { j = part.index(after: j) }
        out.append((num, part[i..<j]))
        i = j
      }
      return out
    }
    for (lp, rp) in zip(lhsParts, rhsParts) where lp != rp {
      let lt = tokens(lp), rt = tokens(rp)
      for ((ln, ls), (rn, rs)) in zip(lt, rt) {
        if ln != rn { return ln }
        if ln {
          let a = ls.drop(while: { $0 == "0" }), b = rs.drop(while: { $0 == "0" })
          if a.count != b.count { return a.count < b.count }
          if a != b { return a < b }
        }
        if ls != rs { return ls < rs }
      }
      if lt.count != rt.count { return lt.count < rt.count }
    }
    return lhsParts.count < rhsParts.count
  }

  static func < (lhs: SemanticVersion, rhs: SemanticVersion) -> Bool {
    if (lhs.major, lhs.minor, lhs.patch) != (rhs.major, rhs.minor, rhs.patch) {
      return (lhs.major, lhs.minor, lhs.patch) < (rhs.major, rhs.minor, rhs.patch)
    }
    switch (lhs.prerelease, rhs.prerelease) {
    case (nil, nil), (nil, _?): return false
    case (_?, nil): return true
    case (let a?, let b?): return comparePrerelease(a, b)
    }
  }
}

struct AppcastItem: Equatable, Sendable {
  let shortVersion: String, buildVersion: String, downloadURL: String
  let length: Int64
  let sha256: String?, edSignature: String?, minimumSystemVersion: String?
}

enum AppUpdateState: Equatable, Sendable {
  case disabled, checking, upToDate(current: String), updateAvailable(latest: String, downloadURL: String), unavailable

  var statusLabel: String {
    switch self {
    case .disabled: return "Off"
    case .checking: return "Checking…"
    case .upToDate: return "Up to date"
    case .updateAvailable(let latest, _): return "Update \(latest)"
    case .unavailable: return "Offline"
    }
  }
}

enum AppUpdateError: LocalizedError, Equatable, Sendable {
  case payloadTooLarge, invalidXML, invalidCurrentVersion, noValidItems

  var errorDescription: String? {
    switch self {
    case .payloadTooLarge: return "Appcast too large"
    case .invalidXML: return "Invalid appcast"
    case .invalidCurrentVersion: return "Invalid app version"
    case .noValidItems: return "No update items"
    }
  }
}

private final class AppcastXMLParser: NSObject, XMLParserDelegate {
  private let maxItems: Int
  private(set) var items: [AppcastItem] = []
  private var inItem = false
  private var textBuffer = ""
  private var shortVersion = "", buildVersion = "", downloadURL = ""
  private var length: Int64 = 0
  private var minimumSystemVersion: String?, sha256: String?, edSignature: String?

  init(maxItems: Int) { self.maxItems = maxItems }

  func parser(
    _ parser: XMLParser, didStartElement elementName: String, namespaceURI: String?,
    qualifiedName qName: String?, attributes attrs: [String: String] = [:]
  ) {
    let local = elementName.split(separator: ":").last.map(String.init) ?? elementName
    textBuffer = ""
    if local == "item" {
      inItem = true
      shortVersion = ""; buildVersion = ""; downloadURL = ""; length = 0
      minimumSystemVersion = nil; sha256 = nil; edSignature = nil
      return
    }
    guard inItem, local == "enclosure" else { return }
    if let url = attrs["url"] { downloadURL = url.trimmingCharacters(in: .whitespacesAndNewlines) }
    if let len = attrs["length"], let parsed = Int64(len), parsed > 0 { length = parsed }
    if let ver = attrs["sparkle:version"], buildVersion.isEmpty { buildVersion = ver }
    if let short = attrs["sparkle:shortVersionString"], shortVersion.isEmpty { shortVersion = short }
    if let digest = attrs["sparkle:sha256"] ?? attrs["sha256"] { sha256 = digest }
    if let sig = attrs["sparkle:edSignature"] { edSignature = sig }
  }

  func parser(_ parser: XMLParser, foundCharacters string: String) {
    if inItem { textBuffer.append(string) }
  }

  func parser(
    _ parser: XMLParser, didEndElement elementName: String, namespaceURI: String?, qualifiedName qName: String?
  ) {
    guard inItem else { return }
    let local = elementName.split(separator: ":").last.map(String.init) ?? elementName
    let value = textBuffer.trimmingCharacters(in: .whitespacesAndNewlines)
    if local == "shortVersionString", !value.isEmpty { shortVersion = value }
    else if local == "version", !value.isEmpty { buildVersion = value }
    else if local == "minimumSystemVersion", !value.isEmpty { minimumSystemVersion = value }
    else if local == "item" {
      inItem = false
      if items.count < maxItems, !shortVersion.isEmpty, !buildVersion.isEmpty,
        let url = URL(string: downloadURL), url.scheme == "https", url.host != nil
      {
        items.append(AppcastItem(
          shortVersion: shortVersion, buildVersion: buildVersion, downloadURL: downloadURL,
          length: length, sha256: sha256, edSignature: edSignature, minimumSystemVersion: minimumSystemVersion))
      }
    }
    textBuffer = ""
  }
}

enum AppUpdateCheck {
  static let defaultAppcastURLString = "https://www.usesynth.ai/synth-code/macos/appcast.xml"
  static let maxAppcastBytes = 256 * 1024
  static let maxAppcastItems = 64
  static let maxConfigBytes = 64 * 1024
  static let requestTimeoutSeconds: TimeInterval = 5.0

  static func isEnabled(
    arguments: [String] = CommandLine.arguments,
    environment: [String: String] = ProcessInfo.processInfo.environment,
    defaults: UserDefaults = .standard, configURL: URL? = nil, fileManager: FileManager = .default
  ) -> Bool {
    if arguments.contains("--offline") || environment["SYNTH_CODE_OFFLINE"] == "1" { return false }
    if let raw = environment["SYNTH_CODE_UPDATE_NOTICE"]?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
      raw == "0" || raw == "false" || raw == "off" { return false }
    if let stored = defaults.object(forKey: "update_notice") as? Bool, !stored { return false }
    let cfg = configURL ?? (
      environment["XDG_CONFIG_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false
      ? URL(fileURLWithPath: environment["XDG_CONFIG_HOME"]!, isDirectory: true).appendingPathComponent("synth-code/config.toml")
      : fileManager.homeDirectoryForCurrentUser.appendingPathComponent(".config/synth-code/config.toml"))
    return !configDisablesUpdateNotice(at: cfg, fileManager: fileManager)
  }

  private static func configDisablesUpdateNotice(at url: URL, fileManager: FileManager) -> Bool {
    guard fileManager.fileExists(atPath: url.path),
      let size = (try? fileManager.attributesOfItem(atPath: url.path)[.size]) as? Int,
      size > 0, size <= maxConfigBytes, let text = try? String(contentsOf: url, encoding: .utf8)
    else { return false }
    for rawLine in text.split(whereSeparator: \.isNewline) {
      let line = rawLine.split(separator: "#", maxSplits: 1, omittingEmptySubsequences: false)[0]
        .trimmingCharacters(in: .whitespaces)
      let parts = line.split(separator: "=", maxSplits: 1)
      if parts.count == 2, parts[0].trimmingCharacters(in: .whitespaces) == "update_notice" {
        let val = parts[1].trimmingCharacters(in: .whitespaces).lowercased()
        if val == "false" || val == "0" { return true }
      }
    }
    return false
  }

  static func parseAppcast(data: Data) throws -> [AppcastItem] {
    guard data.count <= maxAppcastBytes else { throw AppUpdateError.payloadTooLarge }
    let delegate = AppcastXMLParser(maxItems: maxAppcastItems)
    let parser = XMLParser(data: data)
    parser.shouldProcessNamespaces = false
    parser.shouldResolveExternalEntities = false
    parser.delegate = delegate
    guard parser.parse() else { throw AppUpdateError.invalidXML }
    return delegate.items
  }

  static func evaluate(currentVersion: String, appcastData: Data) throws -> AppUpdateState {
    guard let current = SemanticVersion(currentVersion) else { throw AppUpdateError.invalidCurrentVersion }
    let ranked = try parseAppcast(data: appcastData).compactMap { item -> (SemanticVersion, AppcastItem)? in
      SemanticVersion(item.shortVersion).map { ($0, item) }
    }
    guard let newest = ranked.max(by: { $0.0 < $1.0 }) else { throw AppUpdateError.noValidItems }
    return newest.0 > current
      ? .updateAvailable(latest: newest.1.shortVersion, downloadURL: newest.1.downloadURL)
      : .upToDate(current: currentVersion)
  }

  static func feedURL(bundle: Bundle = .main) -> URL? {
    let raw = (bundle.object(forInfoDictionaryKey: "SUFeedURL") as? String) ?? defaultAppcastURLString
    guard let url = URL(string: raw), url.scheme == "https", url.host != nil else { return nil }
    return url
  }

  static func check(
    currentVersion: String? = nil, feedURL: URL? = nil,
    arguments: [String] = CommandLine.arguments,
    environment: [String: String] = ProcessInfo.processInfo.environment,
    defaults: UserDefaults = .standard
  ) async -> AppUpdateState {
    guard isEnabled(arguments: arguments, environment: environment, defaults: defaults) else { return .disabled }
    let ver = currentVersion ?? (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String)
    guard let version = ver, let url = feedURL ?? Self.feedURL() else { return .unavailable }
    let cfg = URLSessionConfiguration.ephemeral
    cfg.timeoutIntervalForRequest = requestTimeoutSeconds
    cfg.timeoutIntervalForResource = requestTimeoutSeconds
    cfg.requestCachePolicy = .reloadIgnoringLocalCacheData
    let session = URLSession(configuration: cfg)
    defer { session.finishTasksAndInvalidate() }
    do {
      var req = URLRequest(url: url)
      req.setValue("SynthCode/\(version)", forHTTPHeaderField: "User-Agent")
      let (data, response) = try await session.data(for: req)
      guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode),
        data.count <= maxAppcastBytes else { return .unavailable }
      return try evaluate(currentVersion: version, appcastData: data)
    } catch {
      return .unavailable
    }
  }
}
