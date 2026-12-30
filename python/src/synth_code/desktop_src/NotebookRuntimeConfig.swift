// Portable runtime and storage configuration resolver for Synth Code Notebook (SUB-1146).
// Self-contained (Foundation + Darwin only) for isolated compilation and testing.
//
// Integration hook for NotebookService.init() when merging lanes (2 lines):
//   let resolved = try NotebookRuntimeConfig.resolve(resources: resources) { Refusal(code: $0.code, detail: $0.detail) }
//   (python, owner, library, environment) = (resolved.python, resolved.owner, resolved.library, resolved.environment)

import Darwin
import Foundation

enum NotebookRuntimeError: LocalizedError, Equatable, Sendable {
  case missingConfig
  case invalidConfig(String)
  case unsafeDirectory(String)
  case overlappingPaths
  case symlinkEscape(String)
  case pythonTooOld(String)
  case pythonUnavailable
  case invalidExecutable(String)

  var code: String {
    switch self {
    case .missingConfig: return "missing_local_config"
    case .invalidConfig: return "invalid_local_config"
    case .unsafeDirectory: return "unsafe_local_folder"
    case .overlappingPaths: return "overlapping_local_folders"
    case .symlinkEscape: return "symlink_escape"
    case .pythonTooOld: return "python_too_old"
    case .pythonUnavailable, .invalidExecutable: return "local_runtime_unavailable"
    }
  }

  var detail: String? {
    switch self {
    case .missingConfig: return "Missing local.json configuration"
    case .invalidConfig(let msg): return msg
    case .unsafeDirectory(let msg): return msg
    case .overlappingPaths: return "Owner profile and notebooks directory must not overlap"
    case .symlinkEscape(let msg): return msg
    case .pythonTooOld(let msg): return msg
    case .pythonUnavailable: return "Python 3.11 or newer not found"
    case .invalidExecutable(let msg): return msg
    }
  }

  var errorDescription: String? { detail ?? code }
}

struct NotebookRuntimeConfig: Equatable, Sendable {
  enum Mode: String, Equatable, Sendable {
    case portable
    case explicit
  }

  static let appSupportDirectoryName = "Synth Code"
  static let minPythonVersion: (Int, Int) = (3, 11)

  private static let allowedExplicitKeys: Set<String> = [
    "SYNTH_NOTEBOOK_PYTHON", "SYNTH_NOTEBOOK_STATE", "SYNTH_NOTEBOOK_LIBRARY",
    "SYNTH_NOTEBOOK_MODEL", "SYNTH_NOTEBOOK_LEAN", "SYNTH_NOTEBOOK_TEX_ROOT",
    "SYNTH_NOTEBOOK_TEX_BIN", "SYNTH_NOTEBOOK_PDF_WHEEL", hostHomeKey,
  ]
  // Where account sign-ins and user-installed tools live. `synth-code desktop install` names it;
  // an explicit configuration without it stays apart from the owner's account.
  private static let hostHomeKey = "SYNTH_NOTEBOOK_HOST_HOME"
  /// Where the person's rules for each project lie. It opens no account, so a copy that stays apart has it too:
  /// without it the notebook sends nothing to a model.
  static let rulesHomeKey = "SYNTH_NOTEBOOK_RULES_HOME"
  private static let optionalToolKeys: [String] = [
    "SYNTH_NOTEBOOK_MODEL", "SYNTH_NOTEBOOK_LEAN", "SYNTH_NOTEBOOK_TEX_ROOT",
    "SYNTH_NOTEBOOK_TEX_BIN", "SYNTH_NOTEBOOK_PDF_WHEEL",
  ]
  private static let optionalProviderEnvKeys: [String] = [
    "SYNTH_NOTEBOOK_PROVIDER", "SYNTH_NOTEBOOK_MODEL_RUNTIME",
    "SYNTH_NOTEBOOK_MODEL_URL", "SYNTH_NOTEBOOK_MODEL_NAME",
    "SYNTH_CODE_OFFLINE",
  ]
  private static let trustedSystemPrefixes: [String] = [
    "/opt/homebrew", "/usr/local", "/Library/Frameworks", "/usr",
  ]
  private static let standardPythonPaths: [String] = [
    "/opt/homebrew/bin/python3",
    "/opt/homebrew/bin/python3.13",
    "/opt/homebrew/bin/python3.12",
    "/opt/homebrew/bin/python3.11",
    "/usr/local/bin/python3",
    "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
    "/usr/bin/python3",
  ]

  let mode: Mode
  let python: URL
  let owner: URL
  let library: URL
  let environment: [String: String]

  static func defaultOwnerURL(
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser
  ) -> URL {
    (canonicalRealpath(homeDirectory.path) ?? homeDirectory.resolvingSymlinksInPath())
      .appendingPathComponent("Library/Application Support", isDirectory: true)
      .appendingPathComponent(appSupportDirectoryName, isDirectory: true)
      .appendingPathComponent("notebook-profile", isDirectory: true)
  }

  static func defaultLibraryURL(
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser
  ) -> URL {
    (canonicalRealpath(homeDirectory.path) ?? homeDirectory.resolvingSymlinksInPath())
      .appendingPathComponent("Library/Application Support", isDirectory: true)
      .appendingPathComponent(appSupportDirectoryName, isDirectory: true)
      .appendingPathComponent("notebooks", isDirectory: true)
  }

  static func toolchainsConfigURL(owner: URL) -> URL {
    owner.appendingPathComponent("toolchains.json", isDirectory: false)
  }

  // The desktop consults this switch before a notebook or its Python worker has opened.
  // Keep the profile selection identical without starting Python or creating any directory.
  static func clientOwner(resources: URL) throws -> String? {
    let (mode, settings) = try readSettings(resources: resources, fileManager: .default)
    guard mode == .explicit else { return nil }
    guard let path = settings["SYNTH_NOTEBOOK_STATE"] else {
      throw NotebookRuntimeError.unsafeDirectory("Missing SYNTH_NOTEBOOK_STATE")
    }
    return try parseAbsolutePath(path, isDirectory: true).path
  }

  /// The builder creates inspection profiles before launch. Never repair or create one from a client.
  static func inspectionOwner(resources: URL?) -> URL? {
    guard let resources, let path = try? clientOwner(resources: resources),
          let info = lstatInfo(path), info.st_mode & S_IFMT == S_IFDIR, info.st_uid == getuid(),
          info.st_mode & 0o077 == 0 else { return nil }
    let owner = URL(fileURLWithPath: path, isDirectory: true)
    guard let canonical = canonicalRealpath(path), comparableParts(canonical) == comparableParts(owner) else { return nil }
    // Inspect parents before their children. A linked account or draft directory
    // must never redirect a private inspection to another home.
    let directories = [
      ".config", ".config/synth-code", ".config/synth-code/chatgpt", ".codex",
      ".local", ".local/state", ".synth-code", ".synth-code/sessions", "Drafts", "Threads", "sessions",
    ]
    for name in directories {
      var entry = Darwin.stat()
      let child = owner.appendingPathComponent(name, isDirectory: false)
      if Darwin.lstat(child.path, &entry) != 0 {
        guard errno == ENOENT else { return nil }
        continue
      }
      guard entry.st_mode & S_IFMT == S_IFDIR, entry.st_uid == getuid(), entry.st_mode & 0o022 == 0 else {
        return nil
      }
    }
    return owner
  }

  /// The picker looks for SYNTH_CODE_HOME before HOME. Only a named private home
  /// may supply its saved choices. Keep a launcher's explicit local engine hold.
  static func inspectionEnvironment(_ source: [String: String], resources: URL?) throws -> [String: String] {
    guard let owner = inspectionOwner(resources: resources) else {
      throw NotebookRuntimeError.unsafeDirectory("Inspection profile unavailable")
    }
    let allowed = Set(optionalProviderEnvKeys + optionalToolKeys + ["LANG", "USER", "SYNTH_ON_DEVICE_NO_AUTOSTART"])
    var isolated = source.filter { allowed.contains($0.key) }
    isolated["HOME"] = owner.path
    isolated["TMPDIR"] = owner.path
    isolated["SYNTH_NOTEBOOK_STATE"] = owner.path
    isolated["XDG_STATE_HOME"] = owner.appendingPathComponent(".local/state").path
    isolated["XDG_CONFIG_HOME"] = owner.appendingPathComponent(".config").path
    return isolated
  }

  private static func readSettings(resources: URL, fileManager: FileManager) throws -> (Mode, [String: String]) {
    let configURL = resources.appendingPathComponent("local.json", isDirectory: false)
    guard fileManager.fileExists(atPath: configURL.path) else {
      throw NotebookRuntimeError.missingConfig
    }
    let settings: [String: String]
    do {
      settings = try JSONDecoder().decode([String: String].self, from: Data(contentsOf: configURL))
    } catch {
      throw NotebookRuntimeError.invalidConfig("Invalid local.json")
    }

    let mode: Mode
    if let rawMode = settings["mode"] {
      guard rawMode == Mode.portable.rawValue else {
        throw NotebookRuntimeError.invalidConfig("Unsupported local.json mode: \(rawMode)")
      }
      guard settings.count == 1 else {
        throw NotebookRuntimeError.invalidConfig("Portable local.json must not include machine paths")
      }
      mode = .portable
    } else {
      guard Set(settings.keys).isSubset(of: allowedExplicitKeys) else {
        throw NotebookRuntimeError.invalidConfig("Unknown keys in local.json")
      }
      mode = .explicit
    }
    return (mode, settings)
  }

  static func resolve<E: Error>(
    resources: URL,
    bundleURL: URL = Bundle.main.bundleURL,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
    environment processEnvironment: [String: String] = ProcessInfo.processInfo.environment,
    fileManager: FileManager = .default,
    probePythonVersion: ((URL) -> (Int, Int)?)? = nil,
    mapError: (NotebookRuntimeError) -> E
  ) throws -> NotebookRuntimeConfig {
    do {
      return try resolve(
        resources: resources,
        bundleURL: bundleURL,
        homeDirectory: homeDirectory,
        environment: processEnvironment,
        fileManager: fileManager,
        probePythonVersion: probePythonVersion
      )
    } catch let error as NotebookRuntimeError {
      throw mapError(error)
    }
  }

  static func resolve(
    resources: URL,
    bundleURL: URL = Bundle.main.bundleURL,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
    environment launchEnvironment: [String: String] = ProcessInfo.processInfo.environment,
    fileManager: FileManager = .default,
    probePythonVersion: ((URL) -> (Int, Int)?)? = nil
  ) throws -> NotebookRuntimeConfig {
    let (mode, settings) = try readSettings(resources: resources, fileManager: fileManager)
    #if SYNTH_DEVELOPMENT_CONTROL
    let processEnvironment = mode == .explicit && settings[hostHomeKey] == nil
      ? try inspectionEnvironment(launchEnvironment, resources: resources)
      : launchEnvironment
    #else
    let processEnvironment = launchEnvironment
    #endif

    let canonicalHome = canonicalRealpath(homeDirectory.path) ?? homeDirectory.resolvingSymlinksInPath()
    let ownerURL = try resolveStorageURL(
      envKey: "SYNTH_NOTEBOOK_STATE",
      mode: mode,
      settings: settings,
      processEnvironment: processEnvironment,
      defaultURL: defaultOwnerURL(homeDirectory: canonicalHome)
    )
    let libraryURL = try resolveStorageURL(
      envKey: "SYNTH_NOTEBOOK_LIBRARY",
      mode: mode,
      settings: settings,
      processEnvironment: processEnvironment,
      defaultURL: defaultLibraryURL(homeDirectory: canonicalHome)
    )
    guard !pathsOverlap(ownerURL, libraryURL) else {
      throw NotebookRuntimeError.overlappingPaths
    }
    let owner = try ensurePrivateDirectory(ownerURL)
    let library = try ensurePrivateDirectory(libraryURL)

    let python = try resolvePython(
      mode: mode,
      settings: settings,
      bundleURL: bundleURL,
      homeDirectory: canonicalHome,
      processEnvironment: processEnvironment,
      forbiddenRoots: [owner, library],
      fileManager: fileManager,
      probeVersion: probePythonVersion ?? Self.probePythonVersion
    )

    var childEnv: [String: String] = [
      "HOME": owner.path,
      "TMPDIR": owner.path,
      "PATH": "/usr/bin:/bin",
      "LANG": "en_US.UTF-8",
      "SYNTH_NOTEBOOK_PYTHON": python.path,
      "SYNTH_NOTEBOOK_STATE": owner.path,
      "SYNTH_NOTEBOOK_LIBRARY": library.path,
    ]
    #if SYNTH_DEVELOPMENT_CONTROL
    if processEnvironment["SYNTH_ON_DEVICE_NO_AUTOSTART"] == "1" { childEnv["SYNTH_ON_DEVICE_NO_AUTOSTART"] = "1" }
    #endif
    for key in optionalToolKeys {
      if let envValue = processEnvironment[key] {
        if envValue.isEmpty || envValue.hasPrefix("/") {
          childEnv[key] = envValue
        }
      } else if mode == .explicit, let configValue = settings[key], configValue.hasPrefix("/") {
        childEnv[key] = configValue
      }
    }
    for key in optionalProviderEnvKeys {
      if let envValue = processEnvironment[key],
        !envValue.isEmpty,
        envValue.count <= 256,
        !envValue.contains("\0"),
        !envValue.contains("\n"),
        !envValue.contains("\r") {
        childEnv[key] = envValue
      }
    }
    let hostHome = mode == .portable
      ? canonicalHome
      : try settings[hostHomeKey].map { try parseAbsolutePath($0, isDirectory: true) }
    // The project's record of findings lives there. A configuration that names no host home stays apart from it.
    if let home = synthCodeHome(environment: processEnvironment, hostHome: hostHome) {
      childEnv["SYNTH_CODE_HOME"] = home.path
    }
    childEnv[rulesHomeKey] = (hostHome ?? canonicalHome).path
    if let hostHome {
      childEnv[hostHomeKey] = hostHome.path
      if let rawPath = processEnvironment["PATH"] {
        let filtered = rawPath.split(separator: ":").map(String.init).filter { entry in
          guard entry.hasPrefix("/"), !entry.contains("\0") else { return false }
          let url = URL(fileURLWithPath: entry, isDirectory: true).standardizedFileURL
          return !pathsOverlap(url, owner) && !pathsOverlap(url, library)
        }
        if !filtered.isEmpty {
          childEnv["SYNTH_NOTEBOOK_HOST_PATH"] = filtered.joined(separator: ":")
        }
      }
    }

    return NotebookRuntimeConfig(
      mode: mode,
      python: python,
      owner: owner,
      library: library,
      environment: childEnv
    )
  }

  /// The folder that the app's runtime uses, by the rule of `VisualPanelBridgePaths.resolve`.
  static func synthCodeHome(environment: [String: String], hostHome: URL?) -> URL? {
    #if SYNTH_DEVELOPMENT_CONTROL
    guard hostHome != nil else { return nil }
    #endif
    if let named = environment["SYNTH_CODE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines), !named.isEmpty {
      return URL(fileURLWithPath: (named as NSString).expandingTildeInPath, isDirectory: true).standardizedFileURL
    }
    return hostHome?.appendingPathComponent(".synth-code", isDirectory: true)
  }

  /// The same folder for a worker that has no resolved configuration: what this app's own `local.json` names.
  /// A copy that names no host home gets none, so it never reads the person's folder.
  static func synthCodeHome(
    resources: URL?,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
    environment: [String: String] = ProcessInfo.processInfo.environment
  ) -> URL? {
    synthCodeHome(environment: environment, hostHome: namedHome(resources: resources, homeDirectory: homeDirectory))
  }

  /// The home that this app's own `local.json` lets it use, or nil for a copy that stays apart.
  static func namedHome(
    resources: URL?,
    homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser
  ) -> URL? {
    let settings = localSettings(resources)
    return settings["mode"] == Mode.portable.rawValue
      ? homeDirectory
      : settings[hostHomeKey].flatMap { try? parseAbsolutePath($0, isDirectory: true) }
  }

  private static func localSettings(_ resources: URL?) -> [String: String] {
    let file = resources?.appendingPathComponent("local.json", isDirectory: false)
    return file.flatMap { try? Data(contentsOf: $0) }
      .flatMap { try? JSONDecoder().decode([String: String].self, from: $0) } ?? [:]
  }

  /// The usual owner's folders in the home folder, as in `known_notebooks.py`.
  private static let usualOwners = [
    "Library/Application Support/Synth Code/Notebook",
    "Library/Application Support/Synth Code/notebook-profile",
    ".local/share/synth-code/notebook/state",
  ]

  /// The owner's folder, by the rule of `resolveStorageURL`, when it is not a usual one. The client closes the
  /// usual ones to agents by itself, and has to be told of another.
  static func movedOwner(resources: URL?, environment: [String: String]) -> String? {
    let key = "SYNTH_NOTEBOOK_STATE"
    guard let named = environment[key] ?? localSettings(resources)[key],
      let folder = try? parseAbsolutePath(named, isDirectory: true)
    else { return nil }
    let real = { (path: String) in canonicalRealpath(path)?.path ?? path }
    let place = real(folder.path)
    if let home = environment["HOME"], usualOwners.contains(where: { real("\(home)/\($0)") == place }) { return nil }
    return place
  }

  /// What a client is told of the owner's folder: its place, nothing for a usual one, and an empty name for a
  /// profile that cannot be read. An empty name opens no profile, where no name at all would open the usual one.
  static func ownerForClient(resources: URL?, environment: [String: String]) -> String? {
    if let named = environment["SYNTH_NOTEBOOK_STATE"] {
      guard (try? parseAbsolutePath(named, isDirectory: true)) != nil else { return "" }
    } else {
      guard let resources else { return "" }
      do { _ = try clientOwner(resources: resources) } catch { return "" }
    }
    return movedOwner(resources: resources, environment: environment)
  }

  private static func resolveStorageURL(
    envKey: String,
    mode: Mode,
    settings: [String: String],
    processEnvironment: [String: String],
    defaultURL: URL
  ) throws -> URL {
    if let raw = processEnvironment[envKey] {
      return try parseAbsolutePath(raw, isDirectory: true)
    }
    if mode == .explicit {
      guard let raw = settings[envKey] else {
        throw NotebookRuntimeError.unsafeDirectory("Missing \(envKey)")
      }
      return try parseAbsolutePath(raw, isDirectory: true)
    }
    return defaultURL
  }

  private static func parseAbsolutePath(_ raw: String, isDirectory: Bool) throws -> URL {
    guard raw.hasPrefix("/"), !raw.contains("\0") else {
      throw NotebookRuntimeError.unsafeDirectory("Absolute path required")
    }
    let parts = raw.split(separator: "/")
    guard !parts.contains("..") else {
      throw NotebookRuntimeError.unsafeDirectory("Canonical path required")
    }
    // `standardizedFileURL` drops /private once the folder exists, so the same path would differ the second time.
    return URL(
      fileURLWithPath: "/" + parts.filter { $0 != "." }.joined(separator: "/"), isDirectory: isDirectory)
  }

  /// The parts of a path in one spelling: /private/tmp and /tmp are one folder, whether it exists or not.
  private static func comparableParts(_ url: URL) -> [String] {
    let parts = url.standardizedFileURL.pathComponents
    guard parts.count > 2, parts[1] == "private", ["tmp", "var", "etc"].contains(parts[2]) else { return parts }
    return [parts[0]] + parts[2...]
  }

  private static func isRelativePath(_ child: URL, to parent: URL) -> Bool {
    let childParts = comparableParts(child)
    let parentParts = comparableParts(parent)
    guard childParts.count >= parentParts.count else { return false }
    return Array(childParts.prefix(parentParts.count)) == parentParts
  }

  private static func pathsOverlap(_ first: URL, _ second: URL) -> Bool {
    isRelativePath(first, to: second) || isRelativePath(second, to: first)
  }

  private static func lstatInfo(_ path: String) -> Darwin.stat? {
    var info = Darwin.stat()
    return Darwin.lstat(path, &info) == 0 ? info : nil
  }

  private static func statInfo(_ path: String) -> Darwin.stat? {
    var info = Darwin.stat()
    return stat(path, &info) == 0 ? info : nil
  }

  private static func canonicalRealpath(_ path: String) -> URL? {
    guard let resolvedPtr = Darwin.realpath(path, nil) else { return nil }
    defer { Darwin.free(resolvedPtr) }
    return URL(fileURLWithPath: String(cString: resolvedPtr))
  }

  private static func ensurePrivateDirectory(_ directory: URL) throws -> URL {
    let targetPath = directory.path
    if let existing = lstatInfo(targetPath) {
      if (existing.st_mode & S_IFMT) == S_IFLNK {
        throw NotebookRuntimeError.symlinkEscape("Directory must not be a symlink")
      }
      guard (existing.st_mode & S_IFMT) == S_IFDIR else {
        throw NotebookRuntimeError.unsafeDirectory("Expected directory")
      }
    } else {
      var missing: [URL] = []
      var cursor = directory
      while lstatInfo(cursor.path) == nil {
        missing.append(cursor)
        let parent = cursor.deletingLastPathComponent()
        if parent.path == cursor.path { break }
        cursor = parent
      }
      if let ancestorInfo = lstatInfo(cursor.path) {
        guard (ancestorInfo.st_mode & S_IFMT) == S_IFDIR,
          canonicalRealpath(cursor.path)?.path == cursor.path else {
          throw NotebookRuntimeError.symlinkEscape("Ancestor traverses a symlink")
        }
      }
      for folder in missing.reversed() {
        if Darwin.mkdir(folder.path, 0o700) != 0 && errno != EEXIST {
          throw NotebookRuntimeError.unsafeDirectory("Cannot create private directory")
        }
      }
    }

    guard let info = lstatInfo(targetPath) else {
      throw NotebookRuntimeError.unsafeDirectory("Directory unavailable")
    }
    guard (info.st_mode & S_IFMT) != S_IFLNK,
      canonicalRealpath(targetPath)?.path == targetPath else {
      throw NotebookRuntimeError.symlinkEscape("Directory traverses a symlink")
    }
    guard (info.st_mode & S_IFMT) == S_IFDIR,
      info.st_uid == getuid(),
      (info.st_mode & 0o077) == 0 else {
      throw NotebookRuntimeError.unsafeDirectory("Owner-only 0700 directory required")
    }
    return directory
  }

  private static func validateExecutable(
    _ candidate: URL,
    forbiddenRoots: [URL],
    containmentRoot: URL?,
    allowVenvSymlink: Bool,
    fileManager: FileManager
  ) throws -> URL {
    let candidatePath = candidate.standardizedFileURL.path
    guard let linkInfo = lstatInfo(candidatePath) else {
      throw NotebookRuntimeError.pythonUnavailable
    }
    let isLink = (linkInfo.st_mode & S_IFMT) == S_IFLNK
    guard let resolved = canonicalRealpath(candidatePath) else {
      if isLink { throw NotebookRuntimeError.symlinkEscape("Broken executable symlink") }
      throw NotebookRuntimeError.invalidExecutable("Executable unavailable")
    }
    for root in forbiddenRoots {
      let resolvedRoot = canonicalRealpath(root.path) ?? root
      if pathsOverlap(candidate, root) || pathsOverlap(candidate, resolvedRoot) {
        throw NotebookRuntimeError.invalidExecutable("Executable overlaps protected directory")
      }
      if pathsOverlap(resolved, root) || pathsOverlap(resolved, resolvedRoot) {
        throw NotebookRuntimeError.symlinkEscape("Executable symlink targets protected directory")
      }
    }
    guard let info = statInfo(resolved.path),
      (info.st_mode & S_IFMT) == S_IFREG,
      Darwin.access(resolved.path, X_OK) == 0,
      info.st_uid == getuid() || info.st_uid == 0,
      (info.st_mode & 0o002) == 0 else {
      throw NotebookRuntimeError.invalidExecutable("Untrusted or non-executable binary")
    }
    guard let parentInfo = statInfo(resolved.deletingLastPathComponent().path),
      (parentInfo.st_mode & 0o002) == 0 else {
      if isLink { throw NotebookRuntimeError.symlinkEscape("Symlink target in world-writable directory") }
      throw NotebookRuntimeError.invalidExecutable("Executable in world-writable directory")
    }

    if let containmentRoot {
      let anchor = canonicalRealpath(containmentRoot.path) ?? containmentRoot.resolvingSymlinksInPath()
      guard isRelativePath(resolved, to: anchor) else {
        throw NotebookRuntimeError.symlinkEscape("Executable escapes trusted root")
      }
    } else if isLink {
      let candidateParent = canonicalRealpath(candidate.deletingLastPathComponent().path)?.path
      let sameDir = candidateParent != nil && resolved.deletingLastPathComponent().path == candidateParent
      let trustedPair = trustedSystemPrefixes.contains { prefix in
        let prefixURL = URL(fileURLWithPath: prefix, isDirectory: true)
        return isRelativePath(candidate, to: prefixURL) && isRelativePath(resolved, to: prefixURL)
      }
      let venvCfg = candidate.deletingLastPathComponent()
        .deletingLastPathComponent()
        .appendingPathComponent("pyvenv.cfg", isDirectory: false).path
      let isVenv = allowVenvSymlink && fileManager.fileExists(atPath: venvCfg)
      guard sameDir || trustedPair || isVenv else {
        throw NotebookRuntimeError.symlinkEscape("Executable symlink escapes trusted directory")
      }
    }
    return resolved
  }

  private static func semverKey(_ name: String) -> ([Int], String) {
    var nums: [Int] = []
    var current = ""
    for ch in name {
      if ch.isNumber { current.append(ch) }
      else if !current.isEmpty {
        if let val = Int(current) { nums.append(val) }
        current = ""
      }
    }
    if !current.isEmpty, let val = Int(current) { nums.append(val) }
    return (nums, name)
  }

  private static func bundledPythonCandidates(
    bundleURL: URL,
    homeDirectory: URL,
    processEnvironment: [String: String],
    fileManager: FileManager
  ) -> [(URL, URL?, Bool)] {
    var candidates: [(URL, URL?, Bool)] = []
    let cliDir = bundleURL.appendingPathComponent("Contents/Resources/cli", isDirectory: true)
    for rel in ["venv/bin/python3", "venv/bin/python", "bin/python3", "bin/python", "python3", "python"] {
      let url = cliDir.appendingPathComponent(rel, isDirectory: false)
      if lstatInfo(url.path) != nil {
        candidates.append((url, bundleURL, false))
      }
    }
    let bundledRoot: URL
    if let xdg = processEnvironment["XDG_DATA_HOME"], xdg.hasPrefix("/"), !xdg.contains("\0") {
      bundledRoot = URL(fileURLWithPath: xdg, isDirectory: true)
        .appendingPathComponent("synth-code/bundled", isDirectory: true)
    } else {
      bundledRoot = homeDirectory
        .appendingPathComponent(".local/share/synth-code/bundled", isDirectory: true)
    }
    if let rootInfo = lstatInfo(bundledRoot.path),
      (rootInfo.st_mode & S_IFMT) == S_IFDIR,
      let entries = try? fileManager.contentsOfDirectory(at: bundledRoot, includingPropertiesForKeys: nil) {
      let versionDirs = entries.filter { entry in
        guard let st = lstatInfo(entry.path) else { return false }
        return (st.st_mode & S_IFMT) == S_IFDIR
      }.sorted { lhs, rhs in
        let a = semverKey(lhs.lastPathComponent), b = semverKey(rhs.lastPathComponent)
        if a.0 != b.0 { return b.0.lexicographicallyPrecedes(a.0) }
        return a.1 > b.1
      }
      for versionDir in versionDirs {
        let hasCfg = fileManager.fileExists(
          atPath: versionDir.appendingPathComponent("venv/pyvenv.cfg", isDirectory: false).path
        )
        for rel in ["venv/bin/python3", "venv/bin/python"] {
          let url = versionDir.appendingPathComponent(rel, isDirectory: false)
          if lstatInfo(url.path) != nil {
            candidates.append((url, hasCfg ? nil : versionDir, hasCfg))
          }
        }
      }
    }
    return candidates
  }

  private static func resolvePython(
    mode: Mode,
    settings: [String: String],
    bundleURL: URL,
    homeDirectory: URL,
    processEnvironment: [String: String],
    forbiddenRoots: [URL],
    fileManager: FileManager,
    probeVersion: (URL) -> (Int, Int)?
  ) throws -> URL {
    func check(_ candidate: URL, containment: URL?, allowVenv: Bool, strict: Bool) throws -> (URL?, (Int, Int)?) {
      let resolved = try validateExecutable(
        candidate,
        forbiddenRoots: forbiddenRoots,
        containmentRoot: containment,
        allowVenvSymlink: allowVenv,
        fileManager: fileManager
      )
      guard let version = probeVersion(resolved) else {
        if strict { throw NotebookRuntimeError.invalidExecutable("Unable to verify Python version") }
        return (nil, nil)
      }
      if version < minPythonVersion {
        if strict {
          throw NotebookRuntimeError.pythonTooOld("Python \(version.0).\(version.1) found, 3.11 or newer needed")
        }
        return (nil, version)
      }
      return (resolved, version)
    }

    if let envPy = processEnvironment["SYNTH_NOTEBOOK_PYTHON"] {
      let candidate = try parseAbsolutePath(envPy, isDirectory: false)
      guard let ok = try check(candidate, containment: nil, allowVenv: true, strict: true).0 else {
        throw NotebookRuntimeError.pythonUnavailable
      }
      return ok
    }
    if mode == .explicit {
      guard let cfgPy = settings["SYNTH_NOTEBOOK_PYTHON"] else {
        throw NotebookRuntimeError.pythonUnavailable
      }
      let candidate = try parseAbsolutePath(cfgPy, isDirectory: false)
      guard let ok = try check(candidate, containment: nil, allowVenv: true, strict: true).0 else {
        throw NotebookRuntimeError.pythonUnavailable
      }
      return ok
    }

    var highestRejected: (Int, Int)?
    for (candidate, containment, allowVenv) in bundledPythonCandidates(
      bundleURL: bundleURL,
      homeDirectory: homeDirectory,
      processEnvironment: processEnvironment,
      fileManager: fileManager
    ) {
      let (ok, rejected) = try check(candidate, containment: containment, allowVenv: allowVenv, strict: false)
      if let ok { return ok }
      if let rejected, highestRejected == nil || rejected > highestRejected! {
        highestRejected = rejected
      }
    }

    var discovered: [URL] = []
    if let pathEnv = processEnvironment["PATH"] {
      for dir in pathEnv.split(separator: ":").map(String.init) where dir.hasPrefix("/") && !dir.contains("\0") {
        let base = URL(fileURLWithPath: dir, isDirectory: true)
        for name in ["python3", "python3.13", "python3.12", "python3.11"] {
          discovered.append(base.appendingPathComponent(name, isDirectory: false))
        }
      }
    }
    for path in standardPythonPaths {
      discovered.append(URL(fileURLWithPath: path, isDirectory: false))
    }

    var seen = Set<String>()
    for candidate in discovered {
      guard lstatInfo(candidate.path) != nil,
        let preview = canonicalRealpath(candidate.path)?.path,
        seen.insert(preview).inserted else { continue }
      do {
        let (ok, rejected) = try check(candidate, containment: nil, allowVenv: true, strict: false)
        if let ok { return ok }
        if let rejected, highestRejected == nil || rejected > highestRejected! {
          highestRejected = rejected
        }
      } catch {
        continue
      }
    }

    if let highestRejected {
      throw NotebookRuntimeError.pythonTooOld(
        "Python \(highestRejected.0).\(highestRejected.1) found, 3.11 or newer needed"
      )
    }
    throw NotebookRuntimeError.pythonUnavailable
  }

  static func probePythonVersion(_ executable: URL) -> (Int, Int)? {
    let process = Process()
    process.executableURL = executable
    process.arguments = ["-I", "-S", "-B", "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"]
    process.environment = ["LANG": "en_US.UTF-8"]
    process.currentDirectoryURL = executable.deletingLastPathComponent()
    let output = Pipe()
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    do {
      try process.run()
    } catch {
      return nil
    }
    let deadline = DispatchWorkItem { if process.isRunning { process.terminate() } }
    DispatchQueue.global().asyncAfter(deadline: .now() + 5, execute: deadline)
    defer {
      deadline.cancel()
      if process.isRunning { process.terminate() }
      process.waitUntilExit()
    }
    let data = (try? output.fileHandleForReading.readToEnd()) ?? Data()
    process.waitUntilExit()
    guard process.terminationStatus == 0,
      let text = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines),
      !text.isEmpty else { return nil }
    let trimmed = text.hasPrefix("Python ") ? String(text.dropFirst(7)) : text
    let parts = trimmed.split(separator: ".")
    guard parts.count >= 2, let major = Int(parts[0]), let minor = Int(parts[1]) else { return nil }
    return (major, minor)
  }
}
