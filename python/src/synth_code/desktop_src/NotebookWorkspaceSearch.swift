import AppKit

/// These matches are drawn beside thread hits. No file is opened to build the list.
@MainActor
enum NotebookWorkspaceSearch {
  enum Kind: String {
    case page = "Page", project = "Project", file = "File", view = "View"
    var symbol: String {
      switch self {
      case .page: "doc.text"
      case .project: "folder"
      case .file: "doc"
      case .view: "chart.bar"
      }
    }
  }

  struct Hit {
    let kind: Kind
    let key: String
    let title: String
    let detail: String
    let open: @MainActor () -> Void
    var description: String { [kind.rawValue, title, detail].filter { !$0.isEmpty }.joined(separator: " · ") }
  }

  static func matches(_ words: String, in label: String) -> Bool {
    guard (1...512).contains(words.utf8.count), !label.isEmpty else { return false }
    return label.localizedStandardContains(words)
  }

  static func files(_ paths: [String], matching words: String, open: @escaping @MainActor (String) -> Void) -> [Hit] {
    var seen = Set<String>()
    var hits = [Hit]()
    for path in paths {
      guard !path.hasPrefix("/"), !path.utf8.contains(0), matches(words, in: path),
            !path.split(separator: "/").contains(".."), seen.insert(path).inserted else { continue }
      let parts = path.split(separator: "/")
      guard let name = parts.last else { continue }
      let folder = parts.dropLast().joined(separator: "/")
      let title = folder.isEmpty ? String(name) : String(name) + " · " + folder
      hits.append(Hit(kind: .file, key: "search.file." + path, title: title, detail: "") { open(path) })
      if hits.count == 12 { break }
    }
    return hits
  }
}

extension NotebookProjectTree {
  func workspaceMatches(_ words: String, pages: [NotebookPage],
                        projects: [NotebookRecentProject]) -> [NotebookWorkspaceSearch.Hit] {
    var matches = localMatches?(words) ?? []
    let found = pages.lazy.filter { NotebookWorkspaceSearch.matches(words, in: $0.title) }
    for page in found.prefix(12) {
      let id = page.id
      matches.append(.init(kind: .page, key: "search.page." + id, title: page.title, detail: "") { [weak self] in
        self?.onCommand?("page", id)
      })
    }
    for project in projects.prefix(16) where NotebookWorkspaceSearch.matches(words, in: project.title) {
      matches.append(.init(kind: .project, key: "search.project." + project.id, title: project.title,
                           detail: project.path) { [weak self] in self?.onProject?(project) })
    }
    return matches
  }
}

#if SYNTH_NOTEBOOK
extension NotebookWorkspaceSearch {
  static func views(_ histories: [EvidenceChartHistory], matching words: String,
                    open: @escaping @MainActor (EvidenceSource, UUID) -> Void) -> [Hit] {
    histories.compactMap { view in
      guard !view.archived, let chart = view.current else { return nil }
      let source = chart.source
      let names = source.candidate + " / " + source.baseline
      guard matches(words, in: source.label + " " + names) else { return nil }
      let revision = view.revision
      let title = source.label + " · v\(view.versions.count)"
      return Hit(kind: .view, key: "search.view." + revision.uuidString, title: title,
                 detail: names) { open(source, revision) }
    }
  }
}

extension NotebookCodingHost {
  func localMatches(_ words: String) -> [NotebookWorkspaceSearch.Hit] {
    let generation = controller.generation
    var matches = [NotebookWorkspaceSearch.Hit]()
    if let key = codingRun, let route = codingThreadRoutes[key], desktop?.shows(route) == true,
       let (grant, views) = evidence.savedCharts(in: route) {
      let account = evidence.profile
      matches = NotebookWorkspaceSearch.views(views, matching: words) { [weak self] source, version in
        guard let self, self.controller.generation == generation, self.codingRun == key,
              self.desktop?.shows(route) == true, self.evidence.profile == account,
              (try? self.evidence.access.requireRead(matching: grant)) != nil else { return }
        self.evidence.explore(source, in: route, chart: version)
      }
    }
    guard let id = controller.currentID, let path = controller.workspace.project else { return matches }
    let files = NotebookWorkspaceSearch.files(controller.indexedFiles, matching: words) { [weak self] file in
      guard let self, self.controller.generation == generation, self.controller.currentID == id,
            self.controller.workspace.project == path, self.controller.indexedFiles.contains(file),
            self.evidence.flush() else { return }
      self.controller.research("source", patch: ["path": file, "line": NSNull(), "conflict": NSNull(), "fresh": NSNull()])
    }
    return matches + files
  }
}
#endif
