// The Proof page hears of a Lean file that another program changed. One stream of the system's file events covers
// the project folder and everything under it, so neither the number of folders nor of files opens anything more.
// A link inside the folder is not followed: the page does not read through links either.
import CoreServices
import Foundation

/// Follows from `init` until it is let go of. `onChange` runs on the main queue, once for a burst.
final class NotebookLeanWatch {
  struct Unavailable: Error {}

  /// A burst has ended when nothing came for `quiet`; one that does not end is told every `longest`.
  static let quiet: DispatchTimeInterval = .milliseconds(250)
  static let longest: DispatchTimeInterval = .seconds(2)
  /// Folders in which nothing of the Proof page looks: both the list of files (`notebook_files.py`) and the
  /// walk over the declarations (`notebook_theory_graph.py`) leave them out, and folders with a leading dot.
  static let omitted: Set<String> = ["node_modules", "__pycache__", "build", "target"]

  /// The folder that was asked for.
  let folder: String
  private let stream: FSEventStreamRef
  private let burst: Burst

  init(root: String, onChange: @escaping () -> Void) throws {
    // Events name the real path, whatever links the project was opened through.
    guard let real = realpath(root, nil) else { throw Unavailable() }
    defer { free(real) }
    folder = root
    let path = String(cString: real)
    burst = Burst(root: path, onChange: onChange)
    var context = FSEventStreamContext(
      version: 0, info: Unmanaged.passUnretained(burst).toOpaque(),
      retain: { info in info.map { UnsafeRawPointer(Unmanaged<Burst>.fromOpaque($0).retain().toOpaque()) } },
      release: { info in if let info { Unmanaged<Burst>.fromOpaque(info).release() } },
      copyDescription: nil)
    let flags = kFSEventStreamCreateFlagUseCFTypes | kFSEventStreamCreateFlagFileEvents
      | kFSEventStreamCreateFlagWatchRoot | kFSEventStreamCreateFlagNoDefer
    guard let stream = FSEventStreamCreate(nil, { _, info, count, paths, flags, _ in
      guard let info else { return }
      let paths = Unmanaged<CFArray>.fromOpaque(paths).takeUnretainedValue() as? [String] ?? []
      let marks = UnsafeBufferPointer(start: flags, count: count)
      Unmanaged<Burst>.fromOpaque(info).takeUnretainedValue().came(zip(paths, marks).map { ($0, Int($1)) })
    }, &context, [path] as CFArray, FSEventStreamEventId(kFSEventStreamEventIdSinceNow), 0.05,
      FSEventStreamCreateFlags(flags)) else { throw Unavailable() }
    self.stream = stream
    FSEventStreamSetDispatchQueue(stream, burst.queue)
    guard FSEventStreamStart(stream) else {
      FSEventStreamInvalidate(stream)
      FSEventStreamRelease(stream)
      throw Unavailable()
    }
  }

  deinit {
    burst.close()
    FSEventStreamStop(stream)
    FSEventStreamInvalidate(stream)
    FSEventStreamRelease(stream)
  }

  /// Whether an event may change what a check read: a Lean file, a folder that moved, or events the system lost.
  static func concerns(_ path: String, flags: Int, root: String) -> Bool {
    let lost = kFSEventStreamEventFlagMustScanSubDirs | kFSEventStreamEventFlagRootChanged
    if flags & lost != 0 { return true }
    guard path.hasPrefix(root + "/") else { return false }
    let names = path.dropFirst(root.count + 1).split(separator: "/")
    guard let last = names.last, !names.contains(where: { $0.hasPrefix(".") || omitted.contains(String($0)) })
    else { return false }
    if flags & kFSEventStreamEventFlagItemIsDir != 0 {
      return flags & (kFSEventStreamEventFlagItemRenamed | kFSEventStreamEventFlagItemRemoved) != 0
    }
    return last.lowercased().hasSuffix(".lean")
  }
}

extension NotebookController {
  /// Follows the folder whose files the Proof page reads: a code folder's, not that of the notes beside it.
  func followLean(_ on: Bool) throws {
    guard on, let folder = activeWorkingDirectory else {
      leanWatch = nil
      return
    }
    guard leanWatch?.folder != folder else { return }
    leanWatch = nil
    let bound = generation
    leanWatch = try NotebookLeanWatch(root: folder) { [weak self] in
      self?.inspector.send(["type": "stale", "generation": bound])
      self?.workspace.reloadIfClean()
    }
  }

  /// The project was read again, and its files may be in another folder now.
  func moveLeanWatch() {
    guard leanWatch != nil else { return }
    do { try followLean(true) }
    catch { inspector.send(["type": "notice", "generation": generation, "message": "File changes not followed"]) }
  }
}

/// What came on `queue` and was not told yet.
private final class Burst: @unchecked Sendable {
  let queue = DispatchQueue(label: "synth.notebook.lean-watch", qos: .utility)
  private let root: String
  private let lock = NSLock()
  private var onChange: (() -> Void)?
  private var telling: DispatchWorkItem?
  private var latest: DispatchTime?

  init(root: String, onChange: @escaping () -> Void) {
    self.root = root
    self.onChange = onChange
  }

  func close() {
    lock.lock()
    defer { lock.unlock() }
    onChange = nil
  }

  func came(_ events: [(String, Int)]) {
    guard events.contains(where: { NotebookLeanWatch.concerns($0.0, flags: $0.1, root: root) }) else { return }
    let now = DispatchTime.now(), end = latest ?? now + NotebookLeanWatch.longest
    latest = end
    telling?.cancel()
    let work = DispatchWorkItem { [weak self] in self?.tell() }
    telling = work
    queue.asyncAfter(deadline: min(now + NotebookLeanWatch.quiet, end), execute: work)
  }

  private func tell() {
    (telling, latest) = (nil, nil)
    DispatchQueue.main.async { [weak self] in
      guard let self else { return }
      self.lock.lock()
      let told = self.onChange
      self.lock.unlock()
      told?()
    }
  }
}
