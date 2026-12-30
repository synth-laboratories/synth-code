// What the records say of each claim: a label under its line, and from Today the list of the claims that are not settled.
// `notebook_claim_standing.py` decides the words. Nothing here makes one stronger.
import AppKit

/// What a label asks of the person, as `notebook_claim_standing.Weight` names it.
enum NotebookClaimWeight: String {
  case failed, stale, open, settled, noted

  var tint: NSColor {
    switch self {
    case .failed: return NotebookWorkspace.bad
    case .stale, .open: return NotebookWorkspace.warn
    case .settled: return NotebookWorkspace.text
    case .noted: return NotebookWorkspace.quiet
    }
  }
}

struct NotebookStanding: Codable, Equatable {
  let label: String
  let weight: String
  /// The page that has the record: `theory` or `evidence`.
  let panel: String

  var tint: NSColor { NotebookClaimWeight(rawValue: weight)?.tint ?? NotebookWorkspace.quiet }

  /// After these a label may be another one, though the notebook has the same revision.
  static let changedBy: Set<String> = [
    "theory/check", "theory/cancel", "theory/review", "theory/pin", "evidence/pin", "evidence/withdraw",
    "experiment/decide", "experiment/compare_pin", "experiment/output_pin", "experiment/figure_pin",
    "question/keep", "keep_question/commit_keep", "keep_question/undo_keep",
  ]
}

@MainActor
extension NotebookWorkspace {
  @objc func showClaims() {
    guard !state.dirty else { afterSave { [weak self] in self?.showClaims() }; return }
    request("claims", pageID: state.pageID)
  }

  func openRecord(of block: NotebookBlock) {
    guard let standing = block.standing, !busy else { return }
    afterSave { [weak self] in
      guard let self else { return }
      self.select(block, focus: false)
      self.onResearchAction?(standing.panel, self.ownSelection)
    }
  }

  /// How many claims are not settled, where the page can show it. Only Today has a number.
  private var openClaims: Int { matches == nil && !opensNewPage ? response?.openClaims ?? 0 : 0 }

  func refreshClaims() {
    claimsButton.title = "\(openClaims) open " + (openClaims == 1 ? "claim" : "claims")
    needsLayout = true
  }

  /// The caption, with the number of open claims at its end.
  func placeCaption(hidden: Bool) {
    let path = zoomPath.hasTrail && response?.claimsUnreadable != true && !isMultiSelect
    contextLine.isHidden = hidden || path
    zoomPath.isHidden = hidden || !path
    zoomPath.frame = contextLine.frame
    claimsButton.isHidden = hidden || openClaims == 0
    guard !claimsButton.isHidden else { return }
    var line = contextLine.frame
    let width = min(line.width / 2, ceil(claimsButton.fittingSize.width) + 8)
    claimsButton.frame = NSRect(x: line.maxX - width, y: line.minY - 2, width: width, height: 23)
    line.size.width -= width + 8
    contextLine.frame = line
    zoomPath.frame = line
  }
}
