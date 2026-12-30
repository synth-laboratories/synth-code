import CryptoKit
import Foundation

/// A group is scoped to a local project and account. Its members are opaque thread keys.
struct ResearchGroup: Codable, Equatable {
  enum Tint: String, Codable, CaseIterable { case standard, moss, ocean, plum }
  enum Role: String, Codable, CaseIterable {
    case member = "Member", lead = "Lead", replication = "Replication", reviewer = "Reviewer"
  }
  var name: String
  var members = Set<String>()
  var instructions = ""
  var tint = Tint.standard
  var offers = false
  // Existing single-group files have neither an ID nor roles.
  var identity: UUID? = UUID()
  var roles: [String: Role]?
  var key: String { identity?.uuidString ?? "original" }

  var valid: Bool {
    !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && name.utf8.count <= 80
      && name.rangeOfCharacter(from: .controlCharacters) == nil
      && instructions.utf8.count <= 4096 && !instructions.utf8.contains(0)
      && (roles?.keys.allSatisfy { members.contains($0) } ?? true)
      && members.count <= 128 && members.allSatisfy {
        $0.utf8.count == 64 && $0.utf8.allSatisfy { "0123456789abcdef".utf8.contains($0) }
      }
  }

  mutating func assign(_ member: String, role: Role?) {
    if let role {
      members.insert(member)
      if role != .member {
        if roles == nil { roles = [:] }
        roles?[member] = role
        return
      }
    } else { members.remove(member) }
    roles?.removeValue(forKey: member)
    if roles?.isEmpty == true { roles = nil }
  }

  /// The latest completed reply may name one palette color. All changes require separate review.
  func proposal(_ reply: String, requested: Bool = false) -> Tint? {
    guard (offers || requested), reply.utf8.count <= 160,
          let data = try? JSONDecoder().decode([String: String].self, from: Data(reply.utf8)),
          data.count == 2, data["kind"] == "sidebar_style",
          let name = data["color"], let value = Tint(rawValue: name), value != tint else { return nil }
    return value
  }
}

/// A thread has one place in the tree. Editing a group cannot silently move a thread out of another one.
struct ResearchGroups: Codable, Equatable {
  var version = 1
  var revision = 0
  var groups = [ResearchGroup]()

  var valid: Bool {
    guard version == 1, revision >= 0, revision < Int.max, groups.count <= 32 else { return false }
    var keys = Set<String>(), titles = Set<String>(), used = Set<String>()
    for group in groups {
      let title = group.name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
      guard group.valid, keys.insert(group.key).inserted, titles.insert(title).inserted,
            used.isDisjoint(with: group.members) else { return false }
      used.formUnion(group.members)
    }
    return true
  }

  func containing(_ member: String) -> ResearchGroup? {
    groups.first { $0.members.contains(member) }
  }

  func replacing(_ prior: ResearchGroup?, with change: ResearchGroup?) throws -> Self {
    guard valid, revision < Int.max - 1 else { throw EvidenceError.damaged }
    var next = self
    if let prior {
      guard let index = groups.firstIndex(of: prior) else { throw EvidenceError.conflict }
      if let change {
        guard change.key == prior.key else { throw EvidenceError.changed }
        next.groups[index] = change
      } else { next.groups.remove(at: index) }
    } else if let change { next.groups.append(change) }
    else { throw EvidenceError.unavailable }
    next.revision += 1
    guard next.valid else { throw EvidenceError.capacity }
    return next
  }
}

struct ResearchGroupStore {
  let url: URL
  private static let limit = 2 * 1024 * 1024

  init(root: URL, account: String, project: String) {
    let key = SHA256.hash(data: Data((account + "\0" + project).utf8)).map { String(format: "%02x", $0) }.joined()
    url = root.appendingPathComponent("experiment-groups").appendingPathComponent(key + ".json")
  }

  func read() throws -> ResearchGroups {
    guard FileManager.default.fileExists(atPath: url.path) else { return ResearchGroups() }
    let meta = try url.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey, .isSymbolicLinkKey])
    guard meta.isRegularFile == true, meta.isSymbolicLink == false, let count = meta.fileSize, count <= Self.limit
    else { throw EvidenceError.damaged }
    let bytes = try Data(contentsOf: url)
    let decoder = JSONDecoder()
    let saved: ResearchGroups
    if let file = try? decoder.decode(ResearchGroups.self, from: bytes) { saved = file }
    else {
      guard let fields = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
            fields["groups"] == nil, fields["version"] == nil else { throw EvidenceError.damaged }
      saved = ResearchGroups(groups: [try decoder.decode(ResearchGroup.self, from: bytes)])
    }
    guard saved.valid else { throw EvidenceError.damaged }
    return saved
  }

  func save(_ next: ResearchGroups, replacing previous: ResearchGroups) throws {
    guard previous.valid, next.valid, next.revision == previous.revision + 1 else { throw EvidenceError.changed }
    let bytes = try JSONEncoder().encode(next)
    guard bytes.count <= Self.limit else { throw EvidenceError.capacity }
    try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    var result: Result<Void, Error> = .failure(EvidenceError.conflict)
    var error: NSError?
    NSFileCoordinator().coordinate(writingItemAt: url, options: .forReplacing, error: &error) { target in
      result = Result {
        guard target == url, try read() == previous else { throw EvidenceError.conflict }
        try bytes.write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
      }
    }
    if let error { throw error }
    try result.get()
  }
}
