import AppKit

// MARK: - Typed Wire Models

func str(_ o: Object, _ k: String, _ d: String = "") -> String { o[k] as? String ?? d }
func strs(_ o: Object, _ k: String) -> [String] { o[k] as? [String] ?? [] }
func flag(_ o: Object, _ k: String, _ d: Bool = false) -> Bool { o[k] as? Bool ?? d }

func statusTone(_ status: String) -> StateTone {
  switch status {
  case "active", "ready", "approved", "staged": return .accent
  case "error", "unavailable", "rejected", "withdrawn": return .err
  case "awaiting_approval", "awaiting_env", "degraded", "deprecated", "in_review": return .warn
  default: return .muted
  }
}

/// One line per lifecycle change, named by the plugin: "Removed · acme-read". A commit answers with the state it
/// reached, a change that another client made with the action.
enum PluginLifecycle {
  static let states = [
    "install": "Installed", "install_local": "Installed", "marketplace_install": "Installed", "installed": "Installed",
    "enable": "On", "active": "On", "disable": "Off", "disabled": "Off", "remove": "Removed", "removed": "Removed",
    "update": "Updated", "upgraded": "Updated", "undo": "Update undone", "undone": "Update undone",
    "awaiting_environment": "Waiting", "configure": "Settings changed", "configured": "Settings changed",
    "grant_permission": "Allowed", "granted": "Allowed", "revoke_permission": "Access removed", "revoked": "Access removed",
  ]
  static func line(action: String, plugin: String, version: String? = nil) -> String {
    let ver = version.flatMap { $0.isEmpty ? nil : "v\($0)" }
    return [states[action] ?? "Updated", plugin, ver].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
  }
  /// A plugin that was switched on and still waits is not `On`: the line has what it waits for.
  static func line(changed event: Object, in entries: [PluginListEntry]) -> String {
    let action = event["action"] as? String ?? "", id = event["plugin_id"] as? String ?? ""
    guard action == "enable", let waiting = entries.first(where: { $0.id == id && $0.canTryAgain }) else {
      return line(action: action, plugin: id)
    }
    return [line(action: "awaiting_environment", plugin: id), waiting.waitsFor].compactMap { $0 }.joined(separator: " · ")
  }
}

/// A local plugin snapshot describes its tools, never the owner's GitHub account or repository permissions.
enum GitHubToolStatus: String {
  case unavailable = "Unavailable"
  case unlisted = "No matching plugin"
  case off = "Off"
  case review = "Needs review"
  case waiting = "Waiting"
  case ready = "Ready"

  static func read(_ payload: Object) -> Self {
    guard payload["source_filter"] as? String == "all", payload["query"] as? String == "github",
          let items = payload["items"] as? [Object] else { return .unavailable }
    var states = [Self]()
    for item in items {
      let flags = ["enabled", "ready", "locked"].allSatisfy { key in
        guard let value = item[key] as? NSNumber else { return false }
        return CFGetTypeID(value) == CFBooleanGetTypeID()
      }
      guard flags, let entry = PluginListEntry(item), item["tool_names"] is [String],
            item["status_badge"] is String else { return .unavailable }
      let matches = ([entry.id] + entry.toolNames).contains { name in
        name.lowercased().split(whereSeparator: { !$0.isLetter && !$0.isNumber }).contains("github")
      }
      guard matches else { continue }
      if entry.locked || entry.needsOwner || entry.statusBadge == "revoked" { states.append(.review) }
      else if !entry.enabled { states.append(.off) }
      else if entry.canTryAgain { states.append(.waiting) }
      else if entry.ready && entry.refusalReason == nil && ["ready", "active"].contains(entry.statusBadge) {
        states.append(.ready)
      }
      else { states.append(.unavailable) }
    }
    return [Self.ready, .review, .waiting, .unavailable, .off].first(where: states.contains) ?? .unlisted
  }
}

enum PluginSourceTab: String, CaseIterable, Sendable {
  case all, bundled, local, user, project, community, mcp
  var title: String { rawValue == "mcp" ? "MCP" : rawValue.capitalized }
}

struct PluginListEntry: Equatable, Sendable {
  let id, version, origin, packaging, scope, statusBadge, readiness, runtimeActivity: String
  let sourceBuckets, roles, toolNames: [String]
  let enabled, ready, canDisable, canRemove, experimental: Bool
  let errorCount: Int
  let refusalReason: String?
  /// Why it cannot run yet, in the terminal's words, and the web address that they name.
  let waitsFor: String?, waitsAddress: URL?
  let channel, access, accessLabel: String
  let locked: Bool

  init?(_ r: Object) {
    guard let id = r["id"] as? String, !id.isEmpty else { return nil }
    channel = str(r, "channel", "standard"); access = str(r, "access", "open"); accessLabel = str(r, "access_label", "")
    locked = flag(r, "locked")
    self.id = id; version = str(r, "version", "0.0.0"); origin = str(r, "origin", "local")
    sourceBuckets = r["source_buckets"] as? [String] ?? [origin]
    packaging = str(r, "packaging", "local_plugin"); scope = str(r, "effective_scope", "run")
    statusBadge = str(r, "status_badge", "disabled"); readiness = str(r, "readiness", "disabled")
    runtimeActivity = str(r, "runtime_activity", "inactive")
    enabled = flag(r, "enabled"); ready = flag(r, "ready"); canDisable = flag(r, "can_disable", true)
    canRemove = flag(r, "can_remove"); experimental = flag(r, "experimental")
    roles = strs(r, "roles"); toolNames = strs(r, "tool_names")
    errorCount = r["error_count"] as? Int ?? 0; refusalReason = r["refusal_reason"] as? String
    waitsFor = r["waits_for"] as? String
    waitsAddress = (r["waits_address"] as? String).flatMap(URL.init(string:)).flatMap { $0.scheme == "https" ? $0 : nil }
  }

  var badgeText: String {
    locked ? accessLabel
      : statusBadge == "disabled" ? "Off"
      : needsOwner ? PluginWords.unapproved
      : statusBadge == "revoked" ? PluginWords.removed
      : statusBadge == "awaiting_env" ? "Waiting"
      : PluginWords.human(statusBadge)
  }
  /// The badge with its cause.
  var stateText: String { locked ? badgeText : [badgeText, waitsFor].compactMap { $0 }.joined(separator: " · ") }
  /// It is on, and only its environment is missing: asking again allows nothing new.
  var canTryAgain: Bool { !locked && enabled && statusBadge == "awaiting_env" }
  /// The code of the wait reads as its cause wherever it stands.
  func cause(_ code: String) -> String { code == refusalReason ? waitsFor ?? code : code }
  var tone: StateTone { locked ? .muted : statusTone(statusBadge) }
  var needsOwner: Bool { !locked && statusBadge == "awaiting_approval" }
  var urgency: AgentState.Urgency {
    if needsOwner { return .owner }
    if locked || statusBadge == "disabled" { return .finished }
    switch tone {
    case .err: return .stopped
    case .warn: return .late
    case .accent, .ok, .muted: return .ready
    }
  }
  /// Core has said that the feature is closed to this organization. An answer nobody read is not a closed door.
  var canRequestAccess: Bool { locked && ["locked", "revoked"].contains(access) }
  /// The badge says that a plugin is locked, so this line does not say it again.
  var channelText: String? { channel == "standard" ? nil : locked ? channel.capitalized : "\(channel.capitalized) · \(accessLabel)" }
}

struct MarketplaceListingModel: Equatable, Sendable {
  let packageID, version, displayName, sourceKind, status, publisher, digestShort: String
  let workspaceAccess, computeMode: String
  let capabilities, surfaces: [String]
  let compatible, network, publisherVerified: Bool

  init?(_ r: Object) {
    guard let id = r["package_id"] as? String, !id.isEmpty else { return nil }
    packageID = id; version = str(r, "version", "0.0.0"); displayName = str(r, "display_name", id)
    sourceKind = str(r, "source_kind", "community"); status = str(r, "status", "approved")
    let pub = r["publisher"] as? Object
    publisher = pub.flatMap { $0["display_name"] as? String ?? $0["publisher_id"] as? String }
      ?? r["publisher"] as? String ?? str(r, "publisher_id", "community")
    publisherVerified = pub.flatMap { $0["verified"] as? Bool } ?? flag(r, "publisher_verified")
    digestShort = r["content_digest_short"] as? String ?? String(str(r, "content_digest").prefix(12))
    let perms = r["requested_permissions"] as? Object ?? [:]
    workspaceAccess = r["workspace_access"] as? String ?? str(perms, "workspace_access", "read_only")
    network = r["network"] as? Bool ?? flag(perms, "network")
    computeMode = r["compute_mode"] as? String ?? str(perms, "compute_mode", "on_request")
    capabilities = r["capabilities"] as? [String] ?? strs(perms, "capabilities")
    surfaces = strs(r, "surfaces"); compatible = flag(r, "compatible", true)
  }

  var badgeText: String { PluginWords.human(status) }
  var tone: StateTone { statusTone(status) }
}

struct AuthorPreviewModel: Equatable, Sendable {
  let proposalID, pluginID, version, status, revisionDigest, prompt, maxComputeExposure: String
  let stagedFiles, tools, triggers, intendedRecipients, requestedCapabilities, wideningReasons: [String]
  let executedPluginCode, paidWorkInitiated: Bool

  init?(_ r: Object) {
    let p = r["review_packet"] as? Object ?? r
    guard let proposalID = p["proposal_id"] as? String ?? r["proposal_id"] as? String,
          let pluginID = p["plugin_id"] as? String ?? r["plugin_id"] as? String else { return nil }
    self.proposalID = proposalID; self.pluginID = pluginID
    version = str(p, "version", "0.1.0"); status = str(r, "status", "preview")
    revisionDigest = p["revision_digest"] as? String ?? str(r, "revision_digest")
    prompt = str(p["brief"] as? Object ?? [:], "prompt")
    maxComputeExposure = str(p, "max_compute_exposure", "on_request")
    stagedFiles = strs(p, "staged_files"); tools = strs(p, "tools")
    triggers = strs(p, "triggers"); intendedRecipients = strs(p, "intended_recipients")
    let perms = p["requested_permissions"] as? Object ?? [:]
    requestedCapabilities = strs(perms, "requested_capabilities"); wideningReasons = strs(perms, "widening_reasons")
    executedPluginCode = flag(p, "executed_plugin_code"); paidWorkInitiated = flag(p, "paid_work_initiated")
  }
}

/// What the last `plugin-author test` of these files said, in the runtime's own words.
struct PluginTests: Equatable, Sendable {
  let label: String
  let failed: [String]
  let tone: StateTone?

  init?(_ report: Object) {
    guard let label = report["label"] as? String else { return nil }
    self.label = label
    failed = strs(report, "failed")
    switch report["verdict"] as? String {
    case "failed": tone = .err
    case "build_changed", "host_changed", "unreadable": tone = .warn
    default: tone = nil
    }
  }
}

struct PluginDetailModel: Sendable {
  let entry: PluginListEntry
  let revision: String?
  let contributions: [String: [String]]
  let dependencies, dependents, declaredPermissions, effectivePermissions: [String]
  let roleAccess: [RoleAccess]
  let configMap: [String: String]
  let configValues, configConflicts, recentAttempts, errorCauses, errorCodes, toolAvailability: [String]
  let activeJobsCount: Int
  let tests: PluginTests?
  /// The version that undoing the last update restores, while the service still can.
  let undoVersion: String?
  /// An approval that was given elsewhere and does not count here.
  let approvalNote: String?

  var canUpdate: Bool { entry.canRemove || entry.origin != "bundled" }

  init?(_ r: Object) {
    guard let itemObj = r["item"] as? Object, let entry = PluginListEntry(itemObj) else { return nil }
    self.entry = entry
    let pluginObj = r["plugin"] as? Object
    let rawRev = (pluginObj?["revision"] as? String)
      ?? ((pluginObj?["package"] as? Object)?["revision"] as? String)
      ?? (r["revision"] as? String)
    revision = rawRev.flatMap { $0.isEmpty ? nil : $0 }
    var contrib: [String: [String]] = [:]
    for (k, list) in r["contributions"] as? [String: [Object]] ?? [:] { contrib[k] = list.compactMap { $0["id"] as? String } }
    contributions = contrib
    dependencies = (r["dependencies"] as? [Object] ?? []).compactMap { d in
      guard let t = d["target"] as? String else { return nil }
      return "\(PluginWords.need(t, d["kind"] as? String))\(flag(d, "optional") ? " · Optional" : "")\(flag(d, "satisfied", true) ? "" : " · Missing")"
    }
    dependents = strs(r, "dependents")
    roleAccess = RoleAccess.decode((r["role_access"] as? [Object] ?? []).map { row in
      (row["refusal_reason"] as? String).map { row.merging(["refusal_reason": entry.cause($0)]) { $1 } } ?? row
    })
    let perms = r["permissions"] as? Object ?? [:]
    declaredPermissions = strs(perms, "declared_permissions"); effectivePermissions = strs(perms, "effective_permissions")
    let cfg = r["effective_config"] as? Object ?? [:]; let rawValues = cfg["values"] as? Object ?? [:]
    var map: [String: String] = [:]
    for k in rawValues.keys.sorted() { map[k] = Self.formatConfigValue(rawValues[k]) }
    configMap = map; configValues = map.keys.sorted().map { "\($0) = \(map[$0] ?? "")" }
    configConflicts = (cfg["conflicts"] as? [Object] ?? []).compactMap { c in
      guard let k = c["key"] as? String, let kind = c["kind"] as? String else { return nil }
      return "Conflict · \(k) (\(kind))"
    }
    recentAttempts = (r["recent_attempts"] as? [Object] ?? []).suffix(8).compactMap { a in
      guard let kind = a["kind"] as? String else { return nil }
      let base = "#\(a["seq"] as? Int ?? 0) \(kind)"
      return (a["refusal_code"] as? String).map { "\(base) · \($0)" } ?? base
    }
    let errors = r["recoverable_errors"] as? [Object] ?? []
    errorCauses = errors.compactMap { e in
      guard let code = e["code"] as? String, entry.cause(code) == code else { return nil }  // The state says it already.
      return [e["detail"] as? String ?? PluginWords.human(code), (e["suggested_action"] as? String).map(PluginWords.human)]
        .compactMap { $0 }.joined(separator: " · ")
    }
    errorCodes = errors.compactMap { e in (e["code"] as? String).map { "\($0) (\(str(e, "stage", "runtime")))" } }
    // A tool that works needs no word; one that does not says why.
    toolAvailability = (r["tool_availability"] as? [Object] ?? []).compactMap { t in
      guard let tid = t["tool_id"] as? String, !flag(t, "available") else { return nil }
      return "\(PluginWords.words(tid)) · \(PluginWords.reason(entry.cause(str(t, "reason_code", "unavailable"))))"
    }
    activeJobsCount = (r["active_jobs"] as? [Object] ?? []).count
    tests = (r["test_report"] as? Object).flatMap(PluginTests.init)
    undoVersion = r["undo_version"] as? String
    approvalNote = r["approval_note"] as? String
  }

  static func formatConfigValue(_ value: Any?) -> String {
    guard let value else { return "" }
    if let n = value as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() { return n.boolValue ? "true" : "false" }
    if let list = value as? [Any] { return "[\(list.map { formatConfigValue($0) }.joined(separator: ", "))]" }
    return String(describing: value)
  }
}
