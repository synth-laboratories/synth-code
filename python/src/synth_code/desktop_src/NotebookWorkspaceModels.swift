// SUB-867. Local bridge and view-state contracts.
import AppKit

enum NotebookMode: String, Codable, CaseIterable {
  case agents
  case notebook
  case split
}

struct NotebookRequest: Codable {
  let action: String
  let project: String
  let projectID: String?
  let revision: String?
  let pageID: String?
  let blockID: String?
  let text: String?
  var suffix: String? = nil
  /// The revision that the change to take back made.
  var after: String? = nil
  /// The name of this change. The store can say by it whether the change was made.
  var change: String? = nil
  /// The names of changes whose answer was lost, with a comma between them.
  var asked: String? = nil
  /// A copied list, for the levels that TEXT may not have.
  var html: String? = nil
  /// What of TEXT was copied, and from where, as docs/notebook-authorship.md has it.
  var copied: String? = nil
  /// What of TEXT a person typed since the line was saved.
  var typed: String? = nil
}

/// A change that was sent and not answered yet.
struct NotebookSentChange: Codable {
  let id: String
  let action: String
  /// The open line as it was sent, or nil when the change is not about its text.
  let text: String?
  /// The line that a joined one goes into.
  let into: String?
  /// The words of a captured note.
  var note: String? = nil
}

/// What the store says of a change whose answer was lost.
struct NotebookOutcome: Codable {
  let id: String
  let made: Bool
  let before: String?
  let revision: String?
  let addedBlockID: String?
}

struct NotebookBlock: Codable, Equatable {
  let id: String
  let text: String
  let question: Bool
  let parentID: String?
  var collapsed: Bool? = nil
  var links: [NotebookLink]? = nil
  var questionDetails: NotebookQuestionDetails? = nil
  /// How many lines of the notebook refer to this one.
  var referenceCount: Int? = nil
  /// What the records say of the claim. Nil for a line without a record.
  var standing: NotebookStanding? = nil
  /// What stands where, when the block holds code, a table or an image.
  var parts: [NotebookPart]? = nil
  /// The earlier lines of the page that define a macro of this one.
  var macros: [String]? = nil
  /// Who wrote the line, and each part of it when an agent wrote in it. Nil when that is not recorded.
  var author: NotebookLineAuthor? = nil
  var authors: [NotebookAuthorRun]? = nil
}

struct NotebookQuestionDetails: Codable, Equatable {
  var assumptions: [String]
  var subquestions: [String]
  var possible_answers: [String]
  var contrary_evidence: [String]
  var change_conditions: [String]
  var author: String? = nil
  var status: String? = nil
}

struct NotebookQuestionDraft: Codable {
  let blockID: String
  let fields: [String: [String]]
}

struct NotebookBesideTarget: Codable {
  var pageID: String
  var blockID: String?
}

struct NotebookPage: Codable, Equatable {
  let id: String
  let title: String
  /// No line of it has words. Left out when there are some.
  var empty: Bool?
}

struct NotebookSelection: Equatable, Codable {
  let project: String
  let projectID: String
  let revision: String
  let pageID: String?
  let blockID: String?
  let text: String
  let selectedText: String
  var start: Int? = nil
}

struct NotebookMatch: Codable, Equatable {
  let pageID: String
  let blockID: String?
  let title: String
  let excerpt: String
  var state: String? = nil
}

/// Lines that can be put into a page together, by the name of the line they stand under.
struct NotebookTemplate: Codable, Equatable {
  let id: String
  let name: String
}

struct NotebookResponse: Codable {
  let projectID: String
  let revision: String
  let pageID: String?
  let pageTitle: String?
  let blocks: [NotebookBlock]
  let matches: [NotebookMatch]?
  /// The page that the words after `[[` can make. Nil when a page has that name.
  var newPage: String? = nil
  var focusBlockID: String? = nil
  var projectTitle: String? = nil
  var pages: [NotebookPage]? = nil
  /// The page is the day's own, saved or not.
  var today: Bool? = nil
  /// The blocks of other pages, and of this one, that link to this page.
  var references: [NotebookMatch]? = nil
  var templates: [NotebookTemplate]? = nil
  var outcomes: [NotebookOutcome]? = nil
  /// How many claims of the notebook are not settled. Only Today says it.
  var openClaims: Int? = nil
  var claimsUnreadable: Bool? = nil
  /// Only the answer to `authors` has it.
  var authorship: NotebookAuthorship? = nil
}

enum NotebookSplitGeometry {
  static let minRatio: Double = 0.22
  static let maxRatio: Double = 0.78
  static let defaultSplitRatio: Double = 0.50
  static let defaultInspectorRatio: Double = 0.35
  static let defaultDocumentRatio: Double = 0.62

  static func clampRatio(_ value: Double?, fallback: Double) -> Double {
    guard let value, value.isFinite else { return fallback }
    return min(maxRatio, max(minRatio, value))
  }

  static func coordinateBounds(
    extent: CGFloat,
    divider: CGFloat,
    minLeading: CGFloat,
    minTrailing: CGFloat
  ) -> (min: CGFloat, max: CGFloat)? {
    let usable = extent - divider
    guard usable > 0 else { return nil }
    let rawMin = usable * CGFloat(minRatio)
    let rawMax = usable * CGFloat(maxRatio)
    let safeLead = min(minLeading, usable * 0.45)
    let safeTrail = min(minTrailing, usable * 0.45)
    let lower = min(usable * 0.5, max(rawMin, safeLead))
    let upper = max(lower, min(rawMax, usable - safeTrail))
    return (lower, upper)
  }

  static func leadLength(
    extent: CGFloat,
    divider: CGFloat,
    ratio: Double,
    fallback: Double,
    minLeading: CGFloat,
    minTrailing: CGFloat
  ) -> CGFloat? {
    guard
      let bounds = coordinateBounds(
        extent: extent, divider: divider, minLeading: minLeading, minTrailing: minTrailing)
    else { return nil }
    let usable = extent - divider
    let target = usable * CGFloat(clampRatio(ratio, fallback: fallback))
    return min(bounds.max, max(bounds.min, target))
  }

  static func trailingLength(
    extent: CGFloat,
    ratio: Double?,
    fallback: Double,
    minLeading: CGFloat,
    minTrailing: CGFloat
  ) -> CGFloat {
    guard extent > 0 else { return 0 }
    let clamped = clampRatio(ratio, fallback: fallback)
    let safeLead = min(minLeading, extent * 0.45)
    let safeTrail = min(minTrailing, extent * 0.45)
    let lower = min(extent * 0.5, max(extent * CGFloat(minRatio), safeTrail))
    let upper = max(lower, min(extent * CGFloat(maxRatio), extent - safeLead))
    return min(upper, max(lower, extent * CGFloat(clamped)))
  }
}

struct NotebookViewState: Codable {
  var mode: NotebookMode = .agents
  var projectID: String?
  var revision: String?
  var pageID: String?
  var blockID: String?
  var original = ""
  var draft = ""
  var selectionLocation = 0
  var selectionLength = 0
  var editorOffset: Double = 0
  var splitFraction = NotebookSplitGeometry.defaultSplitRatio
  var inspectorFraction: Double?
  var documentSplitFraction: Double?
  var outlineOffset: Double?
  var tabs: [NotebookPageTab]?
  /// The texts put aside as 0.0.6 has them, in one, and each with its page. Read and set `putAside`.
  var recoveredDraft: String?
  var recoveredDrafts: [NotebookKeptText]?
  var deletedPages: [NotebookDeletedPage]?
  var sidebarHidden: Bool?
  var foldedGroups: [String]?
  var expandedTasks: Set<String>?
  var inspectorVisible: Bool?
  /// The first page beside, as 0.0.6 has it, and all of them. Read and set `besideTargets`.
  var beside: NotebookBesideTarget?
  var besidePages: [NotebookBesideTarget]?
  var captureDraft: String?
  var questionDraft: NotebookQuestionDraft?
  /// What of the draft was copied, and from where.
  var copied: NotebookDraftWords?
  /// The text of a save that has not answered yet.
  var saving: String?
  /// The line that a new line of that save goes under.
  var savingUnder: String?
  /// The change that has not answered yet. 0.0.6 knows only the two above.
  var sent: NotebookSentChange?
  /// The text of keys that wait for an answer of the store.
  var waiting: String?
  /// The words of the draft are those of the line, and not all of the same writers.
  var rewritten: Bool?
  var dirty: Bool { original != draft || rewritten == true || saving.map { $0 != draft } ?? false }
}


protocol NotebookPreferences: AnyObject {
  func string(forKey: String) -> String?
  func data(forKey: String) -> Data?
  func set(_ value: Any?, forKey: String)
  func removeObject(forKey: String)
  /// Keeps what cannot be read under another name, so that nothing is written over it. False when there is nothing.
  func setAside(forKey: String) -> Bool
}

/// The project a start goes back to, and the folder its threads work in.
extension NotebookPreferences {
  var lastProject: String? { string(forKey: "synth.notebook.last-project.v1") }

  /// Nil without a project, and when its folder is gone.
  var lastFolder: String? {
    guard let project = lastProject, FileManager.default.fileExists(atPath: project) else { return nil }
    let known = string(forKey: "synth.notebook.last-folder.v1")?.components(separatedBy: "\n") ?? []
    return known.count == 2 && known[0] == project ? known[1] : project
  }

  func rememberFolder(_ folder: String, of project: String) {
    set(project + "\n" + folder, forKey: "synth.notebook.last-folder.v1")
  }
}

extension UserDefaults: NotebookPreferences {
  func setAside(forKey key: String) -> Bool {
    guard let value = data(forKey: key) else { return false }
    set(value, forKey: key + ".unread-" + UUID().uuidString)
    return true
  }
}
