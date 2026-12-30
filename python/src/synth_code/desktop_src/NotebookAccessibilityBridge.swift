import AppKit
import CryptoKit
import Foundation

// First-class in-app Accessibility (A11y) tree/action engine, Retina Appshots (zero Screen Recording
// permissions required), and owner-private MCP event ring buffer (`desktop-events.jsonl`).

private let desktopEventsFile = "desktop-events.jsonl"
private let desktopAppshotsDir = "appshots"
private let desktopEventsSoftMax = 600
private let desktopEventsKeep = 400
private let desktopA11yMaxNodes = 350

private final class WeakViewBox {
  weak var view: NSView?
  init(_ view: NSView) { self.view = view }
}

@MainActor
final class AppAccessibilitySession {
  private var registry: [String: WeakViewBox] = [:]
  private var eventSeq: Int = 0
  private var loadedSeq = false

  func appendEvent(owner: URL, kind: String, data: NotebookObject = [:]) {
    let url = owner.appendingPathComponent(desktopEventsFile)
    if !loadedSeq {
      loadedSeq = true
      eventSeq = readLastSeq(from: url)
    }
    eventSeq += 1
    let record: NotebookObject = [
      "seq": eventSeq,
      "ts": ISO8601DateFormatter().string(from: Date()),
      "kind": kind,
      "data": data,
    ]
    guard let json = try? JSONSerialization.data(withJSONObject: record, options: [.sortedKeys]),
          var line = String(data: json, encoding: .utf8) else { return }
    line.append("\n")
    guard let bytes = line.data(using: .utf8) else { return }
    let fm = FileManager.default
    if !fm.fileExists(atPath: url.path) {
      fm.createFile(atPath: url.path, contents: bytes, attributes: [.posixPermissions: 0o600])
      return
    }
    if let handle = try? FileHandle(forWritingTo: url) {
      defer { try? handle.close() }
      _ = try? handle.seekToEnd()
      try? handle.write(contentsOf: bytes)
    }
    if eventSeq % 50 == 0 { compactIfNeeded(url: url) }
  }

  private func readLastSeq(from url: URL) -> Int {
    guard let text = try? String(contentsOf: url, encoding: .utf8) else { return 0 }
    for line in text.split(separator: "\n").reversed() {
      guard let data = line.data(using: .utf8),
            let obj = try? JSONSerialization.jsonObject(with: data) as? NotebookObject,
            let seq = obj["seq"] as? Int else { continue }
      return seq
    }
    return 0
  }

  private func compactIfNeeded(url: URL) {
    guard let text = try? String(contentsOf: url, encoding: .utf8) else { return }
    let lines = text.split(separator: "\n")
    guard lines.count > desktopEventsSoftMax else { return }
    let kept = lines.suffix(desktopEventsKeep).joined(separator: "\n") + "\n"
    guard let data = kept.data(using: .utf8) else { return }
    let tmp = url.deletingLastPathComponent().appendingPathComponent(".\(desktopEventsFile).tmp.\(UUID().uuidString)")
    do {
      try data.write(to: tmp, options: .atomic)
      try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: tmp.path)
      _ = try? FileManager.default.replaceItemAt(url, withItemAt: tmp)
    } catch {
      try? FileManager.default.removeItem(at: tmp)
    }
  }

  // MARK: - Accessibility Tree

  func snapshotTree(
    window: NSWindow,
    maxDepth: Int = 10,
    roleFilter: String? = nil,
    query: String? = nil,
    includeHidden: Bool = false,
    maxNodes: Int = desktopA11yMaxNodes
  ) -> NotebookObject {
    registry.removeAll(keepingCapacity: true)
    var elements: [NotebookObject] = []
    var counter = 0
    let needle = query?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let roleNeedle = roleFilter?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let root = window.contentView
    let windowHeight = root?.bounds.height ?? window.frame.height
    let focusedView = window.firstResponder as? NSView

    func walk(_ view: NSView, depth: Int) {
      if elements.count >= maxNodes || depth > maxDepth { return }
      if !includeHidden && (view.isHidden || view.alphaValue <= 0.01) { return }
      let frameInWin = view.convert(view.bounds, to: nil)
      let topY = max(0, windowHeight - frameInWin.maxY)
      let role = classifyRole(view)
      let rawID = view.accessibilityIdentifier()
      let label = extractLabel(view)
      let value = extractValue(view)
      let actions = availableActions(for: view, role: role)
      let meaningful = !rawID.isEmpty || !label.isEmpty || !actions.isEmpty || role == "scroll_area" || role == "text_field"

      if meaningful && frameInWin.width > 1 && frameInWin.height > 1 {
        counter += 1
        let nodeID = !rawID.isEmpty ? "ax:\(rawID)" : "ax:n\(counter)"
        let uniqueID = registry[nodeID] == nil ? nodeID : "\(nodeID)#\(counter)"
        registry[uniqueID] = WeakViewBox(view)

        let matchesRole = roleNeedle == nil || roleNeedle!.isEmpty || role == roleNeedle
        let matchesQuery: Bool
        if let needle, !needle.isEmpty {
          matchesQuery = rawID.lowercased().contains(needle)
            || label.lowercased().contains(needle)
            || value.lowercased().contains(needle)
            || role.contains(needle)
        } else {
          matchesQuery = true
        }

        if matchesRole && matchesQuery {
          var item: NotebookObject = [
            "id": uniqueID,
            "role": role,
            "class": String(describing: type(of: view)),
            "label": label,
            "enabled": (view as? NSControl)?.isEnabled ?? true,
            "focused": focusedView != nil && (focusedView === view || focusedView!.isDescendant(of: view)),
            "frame": [
              "x": Int(frameInWin.origin.x.rounded()),
              "y": Int(topY.rounded()),
              "w": Int(frameInWin.width.rounded()),
              "h": Int(frameInWin.height.rounded()),
            ] as NotebookObject,
            "actions": actions,
          ]
          if !rawID.isEmpty { item["identifier"] = rawID }
          if !value.isEmpty { item["value"] = value }
          if let sv = view as? NSScrollView {
            item["scroll"] = scrollMetrics(sv)
          }
          elements.append(item)
        }
      }
      for sub in view.subviews {
        walk(sub, depth: depth + 1)
      }
    }

    if let root { walk(root, depth: 0) }
    return [
      "window_title": window.title,
      "window_size": [
        "w": Int((root?.bounds.width ?? window.frame.width).rounded()),
        "h": Int(windowHeight.rounded()),
      ] as NotebookObject,
      "element_count": elements.count,
      "truncated": elements.count >= maxNodes,
      "elements": elements,
    ]
  }

  private static let supportedScrollActions = [
    "scroll", "scroll_up", "scroll_down", "page_up", "page_down", "top", "bottom",
  ]
  private static let supportedActions = [
    "press", "click", "focus", "set_value", "type",
  ] + supportedScrollActions

  // MARK: - Accessibility Actions

  func performAction(window: NSWindow, params: NotebookObject) -> NotebookObject {
    guard let action = (params["action"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
          !action.isEmpty else {
      return [
        "error": "missing_action",
        "accepted_actions": Self.supportedActions,
        "accepted_scroll_actions": Self.supportedScrollActions,
      ]
    }
    if registry.isEmpty {
      _ = snapshotTree(window: window)
    }
    guard let view = resolveTarget(window: window, params: params) else {
      return ["error": "target_not_found"]
    }

    switch action {
    case "press", "click":
      if let refusal = privilegedRefusalReason(for: view, action: action, submit: false) {
        return ["ok": false, "error": "privileged_control_refused", "reason": refusal]
      }
      return performClick(on: view, in: window, params: params)
    case "focus":
      let ok = window.makeFirstResponder(view)
      return ["ok": ok, "focused": ok, "target_class": String(describing: type(of: view))]
    case "set_value", "type":
      let text = params["value"] as? String ?? ""
      let submit = params["submit"] as? Bool ?? false
      if let refusal = privilegedRefusalReason(for: view, action: action, submit: submit) {
        return ["ok": false, "error": "privileged_control_refused", "reason": refusal]
      }
      return performSetValue(text, submit: submit, on: view, in: window)
    case "scroll", "scroll_up", "scroll_down", "page_up", "page_down", "top", "bottom":
      return performScroll(on: view, action: action, params: params)
    default:
      return [
        "error": "unsupported_a11y_action:\(action) (accepted: \(Self.supportedActions.joined(separator: ", ")))",
        "accepted_actions": Self.supportedActions,
        "accepted_scroll_actions": Self.supportedScrollActions,
      ]
    }
  }

  /// Refuse accessibility automation on security-sensitive owner controls (approvals, YOLO, send, sign-in).
  private func privilegedRefusalReason(for view: NSView, action: String, submit: Bool) -> String? {
    var cursor: NSView? = view
    while let node = cursor {
      let id = node.accessibilityIdentifier().trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
      if id.hasPrefix("approval.") || node is ApprovalCard {
        return "approvals_require_owner_input"
      }
      if id == "composer.permissions" || id.contains("yolo") {
        return "permissions_require_owner_input"
      }
      if id == "composer.send" {
        return "send_requires_owner_input"
      }
      if submit && id == "composer.input" {
        return "send_requires_owner_input"
      }
      if id.contains("signin") || id.contains("sign_in") || id.contains("sign-in") || id.hasPrefix("auth.") || id.contains("login") {
        return "sign_in_requires_owner_input"
      }
      cursor = node.superview
    }
    let label = extractLabel(view).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if action == "press" || action == "click" {
      if label == "allow" || label.hasPrefix("allow all") || label == "approve" || label == "deny" || label == "yolo" || label.contains("yolo") {
        return "approvals_and_permissions_require_owner_input"
      }
      if label == "send" {
        return "send_requires_owner_input"
      }
      if label.contains("sign in") || label.contains("log in") {
        return "sign_in_requires_owner_input"
      }
    }
    if submit {
      return "submit_requires_owner_input"
    }
    return nil
  }

  private func resolveTarget(window: NSWindow, params: NotebookObject) -> NSView? {
    if let tid = params["target"] as? String, !tid.isEmpty {
      if let box = registry[tid], let v = box.view { return v }
      if let box = registry["ax:\(tid)"], let v = box.view { return v }
    }
    let idFilter = (params["identifier"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
    let labelFilter = (params["label"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let roleFilter = (params["role"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()

    guard let root = window.contentView else { return nil }
    var exactMatch: NSView?
    var partialMatch: NSView?

    func search(_ view: NSView) {
      if exactMatch != nil { return }
      if view.isHidden || view.alphaValue <= 0.01 { return }
      let role = classifyRole(view)
      let roleOK = roleFilter == nil || roleFilter!.isEmpty || role == roleFilter
      if roleOK {
        let rawID = view.accessibilityIdentifier()
        if let idFilter, !idFilter.isEmpty, rawID == idFilter {
          exactMatch = view
          return
        }
        if let labelFilter, !labelFilter.isEmpty {
          let lbl = extractLabel(view).lowercased()
          if lbl == labelFilter {
            exactMatch = view
            return
          }
          if partialMatch == nil && (lbl.contains(labelFilter) || rawID.lowercased().contains(labelFilter)) {
            partialMatch = view
          }
        }
      }
      for sub in view.subviews { search(sub) }
    }

    search(root)
    return exactMatch ?? partialMatch
  }

  private func performClick(on view: NSView, in window: NSWindow, params: NotebookObject) -> NotebookObject {
    if let seg = view as? NSSegmentedControl {
      if let index = params["segment"] as? Int, index >= 0, index < seg.segmentCount {
        seg.selectedSegment = index
        _ = seg.sendAction(seg.action, to: seg.target)
        return ["ok": true, "clicked": "segmented", "segment": index]
      }
      if let segLabel = (params["segment_label"] as? String)?.lowercased() {
        for i in 0..<seg.segmentCount where (seg.label(forSegment: i) ?? "").lowercased() == segLabel {
          seg.selectedSegment = i
          _ = seg.sendAction(seg.action, to: seg.target)
          return ["ok": true, "clicked": "segmented", "segment": i]
        }
      }
    }
    if let button = view as? NSButton {
      button.performClick(nil)
      return ["ok": true, "clicked": "button", "label": extractLabel(button)]
    }
    if let control = view as? NSControl, let action = control.action {
      let ok = control.sendAction(action, to: control.target)
      return ["ok": ok, "clicked": "control", "label": extractLabel(control)]
    }
    let center = view.convert(NSPoint(x: view.bounds.midX, y: view.bounds.midY), to: nil)
    let ts = ProcessInfo.processInfo.systemUptime
    if let down = NSEvent.mouseEvent(
      with: .leftMouseDown, location: center, modifierFlags: [], timestamp: ts,
      windowNumber: window.windowNumber, context: nil, eventNumber: 1, clickCount: 1, pressure: 1.0
    ),
       let up = NSEvent.mouseEvent(
        with: .leftMouseUp, location: center, modifierFlags: [], timestamp: ts + 0.01,
        windowNumber: window.windowNumber, context: nil, eventNumber: 2, clickCount: 1, pressure: 0.0
      ) {
      view.mouseDown(with: down)
      view.mouseUp(with: up)
      return ["ok": true, "clicked": "view_mouse", "label": extractLabel(view)]
    }
    return ["error": "click_dispatch_failed"]
  }

  private func performSetValue(_ value: String, submit: Bool, on view: NSView, in window: NSWindow) -> NotebookObject {
    if let field = view as? NSTextField {
      window.makeFirstResponder(field)
      field.stringValue = value
      if let editor = field.currentEditor() { editor.string = value }
      NotificationCenter.default.post(name: NSControl.textDidChangeNotification, object: field)
      if submit, let action = field.action {
        _ = field.sendAction(action, to: field.target)
      }
      return ["ok": true, "role": "text_field", "length": value.count, "submitted": submit]
    }
    if let textView = view as? NSTextView {
      window.makeFirstResponder(textView)
      textView.string = value
      textView.didChangeText()
      return ["ok": true, "role": "text_view", "length": value.count]
    }
    return ["error": "target_not_text_input"]
  }

  private func performScroll(on view: NSView, action: String, params: NotebookObject) -> NotebookObject {
    let scrollView: NSScrollView?
    if let sv = view as? NSScrollView {
      scrollView = sv
    } else {
      scrollView = view.enclosingScrollView
    }
    guard let sv = scrollView, let doc = sv.documentView else {
      return ["error": "scroll_view_not_found"]
    }
    let maxY = max(0, doc.frame.height - sv.contentSize.height)
    let currentY = sv.contentView.bounds.minY
    let viewport = max(60, sv.contentSize.height)
    let customAmount = ((params["amount"] as? NSNumber)?.doubleValue).map { CGFloat(abs($0)) }
      ?? ((params["delta_y"] as? NSNumber)?.doubleValue).map { CGFloat(abs($0)) }
    let step = customAmount ?? max(120, viewport * 0.45)
    let page = customAmount ?? max(120, viewport * 0.85)
    var targetY = currentY

    switch action {
    case "top":
      targetY = 0
    case "bottom":
      targetY = maxY
    case "scroll_up":
      targetY = currentY - step
    case "scroll_down":
      targetY = currentY + step
    case "page_up":
      targetY = currentY - page
    case "page_down":
      targetY = currentY + page
    case "scroll":
      if let mode = (params["scroll_to"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
         !mode.isEmpty {
        switch mode {
        case "top": targetY = 0
        case "bottom": targetY = maxY
        case "up", "scroll_up": targetY = currentY - step
        case "down", "scroll_down": targetY = currentY + step
        case "page_up": targetY = currentY - page
        case "page_down": targetY = currentY + page
        default:
          return [
            "error": "unsupported_scroll_to:\(mode) (accepted scroll actions: \(Self.supportedScrollActions.joined(separator: ", ")))",
            "accepted_scroll_actions": Self.supportedScrollActions,
          ]
        }
      } else if let explicitY = (params["y"] as? NSNumber)?.doubleValue {
        targetY = CGFloat(explicitY)
      } else if let delta = (params["delta_y"] as? NSNumber)?.doubleValue {
        targetY = currentY + CGFloat(delta)
      }
    default:
      return [
        "error": "unsupported_scroll_action:\(action) (accepted scroll actions: \(Self.supportedScrollActions.joined(separator: ", ")))",
        "accepted_scroll_actions": Self.supportedScrollActions,
      ]
    }

    let clamped = min(maxY, max(0, targetY))
    sv.contentView.scroll(to: NSPoint(x: sv.contentView.bounds.minX, y: clamped))
    sv.reflectScrolledClipView(sv.contentView)
    return ["ok": true, "action": action, "scroll": scrollMetrics(sv)]
  }

  // MARK: - Appshots (Zero Screen-Recording Permission Retina PNG Capture)

  func captureAppshot(window: NSWindow, owner: URL, params: NotebookObject) -> NotebookObject {
    guard let root = window.contentView else { return ["error": "window_content_unavailable"] }
    let targetName = (params["target"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "window"
    let annotate = params["annotate"] as? Bool ?? false

    let targetView: NSView
    if targetName.isEmpty || targetName.lowercased() == "window" {
      targetView = root
    } else if let found = resolveTarget(window: window, params: ["target": targetName, "identifier": targetName, "label": targetName]) {
      targetView = found
    } else {
      return ["error": "appshot_target_not_found:\(targetName)"]
    }

    let bounds = targetView.bounds
    guard bounds.width > 1, bounds.height > 1 else { return ["error": "appshot_empty_bounds"] }
    guard let rep = targetView.bitmapImageRepForCachingDisplay(in: bounds) else {
      return ["error": "appshot_bitmap_failed"]
    }
    targetView.cacheDisplay(in: bounds, to: rep)

    var annotatedCount = 0
    var pngData: Data?
    if annotate {
      let tree = snapshotTree(window: window)
      let items = tree["elements"] as? [NotebookObject] ?? []
      let rendered = NSImage(size: bounds.size)
      rendered.addRepresentation(rep)
      let canvas = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: rep.pixelsWide,
        pixelsHigh: rep.pixelsHigh,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
      )
      if let canvas, let ctx = NSGraphicsContext(bitmapImageRep: canvas) {
        let scaleX = CGFloat(rep.pixelsWide) / bounds.width
        let scaleY = CGFloat(rep.pixelsHigh) / bounds.height
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = ctx
        let cg = ctx.cgContext
        cg.scaleBy(x: scaleX, y: scaleY)
        rendered.draw(in: NSRect(origin: .zero, size: bounds.size))

        let targetInWin = targetView.convert(bounds, to: nil)
        let rootH = root.bounds.height
        let attrs: [NSAttributedString.Key: Any] = [
          .font: NSFont.monospacedSystemFont(ofSize: 9, weight: .bold),
          .foregroundColor: NSColor.white,
        ]
        for (idx, item) in items.prefix(60).enumerated() {
          guard let fr = item["frame"] as? NotebookObject,
                let fx = (fr["x"] as? NSNumber)?.doubleValue,
                let fy = (fr["y"] as? NSNumber)?.doubleValue,
                let fw = (fr["w"] as? NSNumber)?.doubleValue,
                let fh = (fr["h"] as? NSNumber)?.doubleValue else { continue }
          let winRect = NSRect(x: fx, y: Double(rootH) - (fy + fh), width: fw, height: fh)
          let localRect = NSRect(
            x: winRect.origin.x - targetInWin.origin.x,
            y: winRect.origin.y - targetInWin.origin.y,
            width: winRect.width,
            height: winRect.height
          )
          guard localRect.intersects(NSRect(origin: .zero, size: bounds.size)) else { continue }
          NSColor.systemRed.withAlphaComponent(0.75).setStroke()
          let path = NSBezierPath(rect: localRect)
          path.lineWidth = 1.0
          path.stroke()
          let tag = "#\(idx + 1)" as NSString
          let tagSize = tag.size(withAttributes: attrs)
          let pill = NSRect(x: localRect.minX, y: localRect.maxY - tagSize.height - 2, width: tagSize.width + 6, height: tagSize.height + 2)
          NSColor.systemRed.withAlphaComponent(0.88).setFill()
          pill.fill()
          tag.draw(at: NSPoint(x: pill.minX + 3, y: pill.minY + 1), withAttributes: attrs)
          annotatedCount += 1
        }
        NSGraphicsContext.restoreGraphicsState()
        pngData = canvas.representation(using: .png, properties: [:])
      }
    }
    if pngData == nil {
      pngData = rep.representation(using: .png, properties: [:])
    }
    guard let data = pngData else { return ["error": "appshot_encode_failed"] }

    let destURL = resolveAppshotPath(owner: owner, requested: params["save_path"] as? String, target: targetName)
    let dir = destURL.deletingLastPathComponent()
    try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    do {
      try data.write(to: destURL, options: .atomic)
      try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: destURL.path)
    } catch {
      return ["error": "appshot_write_failed:\(error.localizedDescription)"]
    }
    let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    return [
      "ok": true,
      "path": destURL.path,
      "width": rep.pixelsWide,
      "height": rep.pixelsHigh,
      "points_width": Int(bounds.width.rounded()),
      "points_height": Int(bounds.height.rounded()),
      "bytes": data.count,
      "sha256": digest,
      "target": targetName,
      "annotated": annotate,
      "annotated_elements": annotatedCount,
      "window_title": window.title,
    ]
  }

  private func resolveAppshotPath(owner: URL, requested: String?, target: String) -> URL {
    let cleanTarget = target.replacingOccurrences(of: "[^A-Za-z0-9._-]", with: "_", options: .regularExpression)
    let stamp = Int(Date().timeIntervalSince1970 * 1000)
    let fallback = owner.appendingPathComponent(desktopAppshotsDir).appendingPathComponent("appshot-\(stamp)-\(cleanTarget).png")
    guard let requested, requested.hasPrefix("/"), requested.hasSuffix(".png"), !requested.contains("..") else {
      return fallback
    }
    let home = FileManager.default.homeDirectoryForCurrentUser.path
    let allowedPrefixes = [home + "/GitHub/", owner.path + "/", home + "/.gemini/"]
    guard allowedPrefixes.contains(where: { requested.hasPrefix($0) }) else {
      return fallback
    }
    return URL(fileURLWithPath: requested)
  }

  // MARK: - Helpers

  private func classifyRole(_ view: NSView) -> String {
    if view is NSSegmentedControl { return "segmented_control" }
    if view is NSButton { return "button" }
    if let tf = view as? NSTextField { return tf.isEditable ? "text_field" : "label" }
    if view is NSTextView { return "text_view" }
    if view is NSScrollView { return "scroll_area" }
    if let r = view.accessibilityRole() {
      switch r {
      case .button: return "button"
      case .textField, .textArea: return "text_field"
      case .scrollArea: return "scroll_area"
      case .group: return "group"
      case .staticText: return "label"
      default: break
      }
    }
    return "view"
  }

  private func extractLabel(_ view: NSView) -> String {
    if let lbl = view.accessibilityLabel(), !lbl.isEmpty { return String(lbl.prefix(160)) }
    if let btn = view as? NSButton {
      if !btn.title.isEmpty { return String(btn.title.prefix(160)) }
      if let tip = btn.toolTip, !tip.isEmpty { return String(tip.prefix(160)) }
    }
    if let seg = view as? NSSegmentedControl {
      let parts = (0..<seg.segmentCount).compactMap { seg.label(forSegment: $0) }
      if !parts.isEmpty { return parts.joined(separator: " | ") }
    }
    if let tf = view as? NSTextField {
      if let ph = tf.placeholderString, !ph.isEmpty { return String(ph.prefix(160)) }
      if !tf.stringValue.isEmpty { return String(tf.stringValue.prefix(160)) }
    }
    if let tip = view.toolTip, !tip.isEmpty { return String(tip.prefix(160)) }
    return ""
  }

  private func extractValue(_ view: NSView) -> String {
    if let tf = view as? NSTextField, tf.isEditable { return String(tf.stringValue.prefix(240)) }
    if let seg = view as? NSSegmentedControl, seg.selectedSegment >= 0 {
      return seg.label(forSegment: seg.selectedSegment) ?? "\(seg.selectedSegment)"
    }
    if let tv = view as? NSTextView { return String(tv.string.prefix(240)) }
    return ""
  }

  private func availableActions(for view: NSView, role: String) -> [String] {
    var out: [String] = []
    if view is NSButton || view is NSSegmentedControl || role == "button" { out.append("press") }
    if (view as? NSTextField)?.isEditable == true || view is NSTextView {
      out.append(contentsOf: ["focus", "set_value"])
    }
    if view is NSScrollView { out.append(contentsOf: Self.supportedScrollActions) }
    return out
  }

  private func scrollMetrics(_ sv: NSScrollView) -> NotebookObject {
    let docH = sv.documentView?.frame.height ?? 0
    let viewH = sv.contentSize.height
    let maxY = max(0, docH - viewH)
    let offsetY = sv.contentView.bounds.minY
    return [
      "viewport_height": Int(viewH.rounded()),
      "content_height": Int(docH.rounded()),
      "offset_y": Int(offsetY.rounded()),
      "max_y": Int(maxY.rounded()),
      "at_bottom": (docH - sv.contentView.bounds.maxY) <= 32,
    ]
  }
}
