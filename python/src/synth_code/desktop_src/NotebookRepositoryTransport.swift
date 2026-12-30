// A private notebook never supplies a server, cookie, authorization header
// or redirect. The optional client talks only to its signed build's site.
import CryptoKit
import Foundation

struct NotebookRepositorySite: Equatable {
  let web: String
  let api: String

  static let allowedOrigins: Set<String> = ["https://www.usesynth.ai", "https://usesynth.ai"]

  static func isExplicitOffline(
    arguments: [String] = CommandLine.arguments,
    environment: [String: String] = ProcessInfo.processInfo.environment
  ) -> Bool {
    arguments.contains("--offline") || environment["SYNTH_CODE_OFFLINE"] == "1"
  }

  static func resolve(
    infoKey: String,
    arguments: [String] = CommandLine.arguments,
    environment: [String: String] = ProcessInfo.processInfo.environment,
    infoDictionary: [String: Any]? = Bundle.main.infoDictionary
  ) -> Self? {
    guard !isExplicitOffline(arguments: arguments, environment: environment) else { return nil }
    guard let origin = infoDictionary?[infoKey] as? String,
      allowedOrigins.contains(origin) else { return nil }
    return Self(web: origin, api: "https://api.usesynth.ai")
  }

  static var installed: Self? {
    guard !isExplicitOffline() else { return nil }
    #if SYNTH_REPOSITORY_QUALIFICATION
    let origin = "http://127.0.0.1:49272"
    return Self(web: origin, api: origin)
    #else
    return resolve(infoKey: "SynthResearchSite")
    #endif
  }
}

typealias RepositoryRefusal = NotebookService.Refusal

enum NotebookRepositoryWire {
  static let archiveLimit = 16 * 1024 * 1024
  static let partLimit = 512 * 1024

  static func hash(_ data: Data) -> String {
    SHA256.hash(data:data).map { String(format:"%02x",$0) }.joined()
  }

  static func match(_ text: String, _ pattern: String) -> Bool {
    guard text.utf8.count <= 256, let range = text.range(of:pattern,options:.regularExpression)
    else { return false }
    return range == text.startIndex..<text.endIndex
  }

  static func value(_ object: NotebookObject, _ key: String, _ pattern: String) throws -> String {
    guard let text = object[key] as? String, match(text,pattern) else {
      throw RepositoryRefusal(code:"invalid_repository_response")
    }
    return text
  }

  static func digest(_ object: NotebookObject, _ key: String) throws -> String {
    try value(object,key,"[0-9a-f]{64}")
  }

  static func id(_ object: NotebookObject, _ key: String, _ prefix: String) throws -> String {
    try value(object,key,prefix+"_[0-9a-f]{32}")
  }

  static func json(_ data: Data) throws -> NotebookObject {
    guard let v = try JSONSerialization.jsonObject(with:data) as? NotebookObject else {
      throw RepositoryRefusal(code:"invalid_repository_response")
    }
    return v
  }
}

struct NotebookPublicRevision: Equatable {
  let repository: String
  let revision: String
  let manifest: String

  init(_ url: URL) throws {
    let raw = url.absoluteString
    guard raw.utf8.count < 300, let parts = URLComponents(url:url,resolvingAgainstBaseURL:false),
      parts.scheme == "synth-code-research", parts.host == "open", parts.path.isEmpty,
      parts.port == nil, parts.user == nil, parts.password == nil, parts.fragment == nil,
      let items = parts.queryItems, items.map(\.name) == ["repository","revision","manifest"],
      let one = items[0].value, let two = items[1].value, let three = items[2].value,
      raw == "synth-code-research://open?repository=\(one)&revision=\(two)&manifest=\(three)",
      NotebookRepositoryWire.match(one,"repo_[0-9a-f]{32}"),
      NotebookRepositoryWire.match(two,"rev_[0-9a-f]{32}"),
      NotebookRepositoryWire.match(three,"[0-9a-f]{64}") else {
      throw RepositoryRefusal(code:"invalid_public_link")
    }
    repository = one
    revision = two
    manifest = three
  }
  var relative: String { "/repository/r/\(repository)/v/\(revision)" }
}

// Bound the received bytes independently of any Content-Length. No shared
// credential store, permanent cache, client login or follow-up navigation.
private final class NotebookRepositoryRedirects: NSObject, URLSessionTaskDelegate {
  func urlSession(_ session: URLSession, task: URLSessionTask,
    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
    completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
}

struct NotebookRepositoryTransport {
  let site: NotebookRepositorySite

  private enum Domain: String { case repository, community }

  private func receive(_ path: String, method: String = "GET", body: Data? = nil,
                       proof: String? = nil, binding: String? = nil,
                       domain: Domain = .repository, runtime: String? = nil,
                       limit: Int) async throws -> (HTTPURLResponse,Data) {
    guard !NotebookRepositorySite.isExplicitOffline() else {
      throw RepositoryRefusal(code:"offline_mode")
    }
    guard let url = URL(string:site.api + "/v1/" + domain.rawValue + path) else {
      throw RepositoryRefusal(code:"repository_unavailable")
    }
    let config = URLSessionConfiguration.ephemeral
    config.urlCache = nil
    config.httpCookieStorage = nil
    config.urlCredentialStorage = nil
    config.httpShouldSetCookies = false
    config.requestCachePolicy = .reloadIgnoringLocalCacheData
    config.timeoutIntervalForRequest = 15
    config.timeoutIntervalForResource = 90
    let session = URLSession(configuration:config,delegate:NotebookRepositoryRedirects(),delegateQueue:nil)
    defer { session.invalidateAndCancel() }
    var request = URLRequest(url:url)
    request.httpMethod = method
    request.httpBody = body
    request.setValue("identity",forHTTPHeaderField:"Accept-Encoding")
    if body != nil {
      request.setValue(binding == nil ? "application/json":"application/octet-stream",forHTTPHeaderField:"Content-Type")
    }
    if let runtime { request.setValue(runtime,forHTTPHeaderField:"X-Community-Runtime") }
    if let proof { request.setValue("Pair " + proof,forHTTPHeaderField:"Authorization") }
    if let binding { request.setValue(binding,forHTTPHeaderField:"X-Repository-Binding") }
    try Task.checkCancellation()
    let (bytes,response) = try await session.bytes(for:request)
    guard let http = response as? HTTPURLResponse, http.url == url, http.statusCode == 200 else {
      let status = (response as? HTTPURLResponse)?.statusCode
      switch status {
      case 403,409: throw RepositoryRefusal(code:"account_or_target_changed")
      case 404,410: throw RepositoryRefusal(code:"revision_or_transfer_unavailable")
      case 413: throw RepositoryRefusal(code:"package_too_large")
      case 429: throw RepositoryRefusal(code:"repository_rate_limit")
      default: throw RepositoryRefusal(code:"repository_unavailable")
      }
    }
    guard response.expectedContentLength <= Int64(limit) else {
      throw RepositoryRefusal(code:"repository_response_too_large")
    }
    var payload = Data()
    payload.reserveCapacity(min(limit,max(0,Int(response.expectedContentLength))))
    for try await byte in bytes {
      guard payload.count < limit else { throw RepositoryRefusal(code:"repository_response_too_large") }
      payload.append(byte)
    }
    try Task.checkCancellation()
    return (http,payload)
  }

  // The public reader supplies only a server-issued pagination token.
  // Local filters, account fields and notebook identifiers have no wire slot.
  func publicWindow() async throws -> [NotebookObject] {
    var cursor = ""
    var cards: [NotebookObject] = []
    for _ in 0..<2 {
      let path = "/feed?view=discover" + (cursor.isEmpty ? "" : "&cursor="+cursor)
      let (_,bytes) = try await receive(path,domain:.community,limit:1024*1024)
      let page = try NotebookRepositoryWire.json(bytes)
      guard let list = page["items"] as? [NotebookObject], list.count <= 20 else {
        throw RepositoryRefusal(code:"invalid_public_window")
      }
      cards += list
      cursor = page["next"] as? String ?? ""
      if cursor.isEmpty { break }
      guard NotebookRepositoryWire.match(cursor,"[0-9a-f]{64}") else {
        throw RepositoryRefusal(code:"invalid_public_window")
      }
    }
    return cards
  }

  func runtime(_ agent: String, _ pair: String, secret: String,
               grant: String? = nil, task: String? = nil, operation: String? = nil) async throws -> NotebookObject {
    let valid = NotebookRepositoryWire.match
    guard valid(agent,"agent_[0-9a-f]{32}"), valid(pair,"cm_[0-9a-f]{32}"),
          valid(secret,"[0-9a-f]{64}") else { throw RepositoryRefusal(code:"invalid_pair") }
    var packet: NotebookObject = ["agent":agent,"pair":pair]
    if let grant {
      guard valid(grant,"cm_[0-9a-f]{32}") else { throw RepositoryRefusal(code:"invalid_grant") }
      packet["grant"] = grant
      guard let operation, UUID(uuidString:operation) != nil else { throw RepositoryRefusal(code:"invalid_operation") }
      packet["operation"] = operation
      if let task {
        guard valid(task,"question_[0-9a-f]{32}") else { throw RepositoryRefusal(code:"invalid_target") }
        packet["proposal"] = ["action":"follow","id":task]
      }
    }
    let body = try JSONSerialization.data(withJSONObject:packet)
    let (_,result) = try await receive(grant == nil ? "/runtime-status":"/runtime",method:"POST",
      body:body,domain:.community,runtime:secret,limit:32*1024)
    return try NotebookRepositoryWire.json(result)
  }

  nonisolated(nonsending) func json(_ path: String, _ method: String = "GET", _ body: NotebookObject? = nil,
            proof: String? = nil) async throws -> NotebookObject {
    let data = try body.map { try JSONSerialization.data(withJSONObject:$0) }
    let (_,result) = try await receive(path,method:method,body:data,proof:proof,
                                      limit:path.hasPrefix("/releases/") ? 5*1024*1024 : 128*1024)
    return try NotebookRepositoryWire.json(result)
  }

  func part(_ path: String, bytes: Data, proof: String, binding: String) async throws -> NotebookObject {
    let (_,result) = try await receive(path,method:"PUT",body:bytes,proof:proof,binding:binding,limit:128*1024)
    return try NotebookRepositoryWire.json(result)
  }

  func archive(_ link: NotebookPublicRevision, _ pin: NotebookObject, total: Int) async throws -> Data {
    let (response,bytes) = try await receive("/releases/"+link.revision+"/archive",limit:total)
    let expected = try NotebookRepositoryWire.digest(pin,"archive_sha256")
    let revision = try NotebookRepositoryWire.digest(pin,"package_revision")
    guard bytes.count == total, response.value(forHTTPHeaderField:"X-Source-SHA256") == expected,
      response.value(forHTTPHeaderField:"X-Content-SHA256") == expected,
      response.value(forHTTPHeaderField:"X-Package-Revision") == revision,
      NotebookRepositoryWire.hash(bytes) == expected else { throw RepositoryRefusal(code:"archive_changed") }
    return bytes
  }
}
