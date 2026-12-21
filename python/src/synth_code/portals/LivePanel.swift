import AppKit
import SwiftUI

struct Panel: Decodable {
  struct Node: Decodable {
    let name: String
    let x, y: Int
  }
  struct Block: Decodable {
    let kind, label: String
    let value, answer: String?
    let editable: Bool?
    let options: [String]?
    let min, max, number, selected: Int?
    let rows: [[String]]?
    let nodes: [Node]?
    let directed: Bool?
    let edges: [[Int]]?
  }
  let title, digest: String
  let revision, index, epoch: Int
  let ids: [String]
  let names: [String]
  let blocks: [Block]
}

struct Diagram: View {
  let nodes: [Panel.Node]
  let edges: [[Int]]
  let directed: Bool
  var body: some View {
    Canvas { context, size in
      let points = nodes.map {
        CGPoint(
          x: 32 + (size.width - 64) * CGFloat($0.x) / 100,
          y: 25 + (size.height - 50) * CGFloat($0.y) / 100)
      }
      for edge in edges where edge.count == 2 && edge.allSatisfy({ points.indices.contains($0) }) {
        var line = Path()
        line.move(to: points[edge[0]])
        line.addLine(to: points[edge[1]])
        if directed {
          let a = points[edge[0]], b = points[edge[1]]
          let angle = atan2(b.y - a.y, b.x - a.x)
          let tip = CGPoint(x: b.x - 19*cos(angle), y: b.y - 19*sin(angle))
          for offset in [-0.45, 0.45] {
            line.move(to: tip)
            line.addLine(to: CGPoint(x: tip.x - 11*cos(angle + offset), y: tip.y - 11*sin(angle + offset)))
          }
        }
        context.stroke(line, with: .color(.secondary), lineWidth: 1.5)
      }
      for (i, point) in points.enumerated() {
        let circle = Path(
          ellipseIn: CGRect(x: point.x - 18, y: point.y - 18, width: 36, height: 36))
        context.fill(circle, with: .color(.indigo))
        context.draw(Text(nodes[i].name).font(.headline).foregroundColor(.white), at: point)
      }
    }.frame(height: 152)
  }
}

struct Entry: View {
  let label: String
  @State var value: String
  let commit: (String) -> Void
  var body: some View {
    TextField(label, text: $value).onSubmit { commit(value) }
  }
}

struct RangeInput: View {
  let low, high: Int
  @State var number: Double
  let commit: (Int) -> Void
  var body: some View {
    HStack {
      Slider(value: $number, in: Double(low)...Double(high), step: 1) { editing in
        if !editing { commit(Int(number)) }
      }
      Text(String(Int(number))).monospacedDigit()
    }
  }
}

struct Card: View {
  let send: ([String: Any]) -> Void
  @State private var source = 0
  @State private var target = 1
  let block: Panel.Block
  var body: some View {
    VStack(alignment: .leading, spacing: 9) {
      Text(block.label).font(.headline).foregroundStyle(.secondary)
      if let options = block.options {
        HStack {
          ForEach(options.indices, id: \.self) { i in
            Button(options[i]) { send(["kind":"choose", "selected":i]) }
              .disabled(i == block.selected)
          }
        }
      } else if let low = block.min, let high = block.max, let n = block.number {
        RangeInput(low: low, high: high, number: Double(n)) {
          send(["kind":"slide", "number":$0])
        }
      } else if block.kind == "form" {
        Entry(label: block.label, value: block.answer ?? "") {
          send(["kind":"submit", "answer":$0])
        }
      } else if let rows = block.rows {
        Grid(alignment: .leading, horizontalSpacing: 28, verticalSpacing: 8) {
          ForEach(rows.indices, id: \.self) { i in
            GridRow {
              ForEach(rows[i].indices, id: \.self) { j in
                if block.editable == true && i > 0 {
                  Entry(label: rows[0][j], value: rows[i][j]) {
                    send(["kind":"cell", "row":i, "column":j, "value":$0])
                  }
                } else {
                  Text(verbatim: rows[i][j]).font(.body).monospacedDigit()
                }
              }
            }
          }
        }
      } else if let nodes = block.nodes {
        if block.editable == true && nodes.count > 1 {
          HStack {
            Picker("From", selection: $source) {
              ForEach(nodes.indices, id: \.self) { i in Text(nodes[i].name).tag(i) }
            }
            Picker("To", selection: $target) {
              ForEach(nodes.indices, id: \.self) { i in Text(nodes[i].name).tag(i) }
            }
            Button("Toggle link") { send(["kind":"toggle","from":source,"to":target]) }
              .disabled(source == target)
          }
        }
        Diagram(nodes: nodes, edges: block.edges ?? [], directed: block.directed == true)
        Text((block.edges ?? []).compactMap { edge -> String? in
          guard edge.count == 2, edge.allSatisfy({ nodes.indices.contains($0) }) else { return nil }
          return nodes[edge[0]].name + (block.directed == true ? " → " : " — ") + nodes[edge[1]].name
        }.joined(separator: ", ")).font(.caption)
      } else {
        Text(verbatim: block.value ?? "")
          .font(
            block.kind == "metric"
              ? .title2.weight(.medium)
              : block.kind == "code" ? .system(.body, design: .monospaced) : .body
          )
          .lineSpacing(4).fixedSize(horizontal: false, vertical: true)
      }
    }.frame(maxWidth: .infinity, alignment: .leading).padding(16)
      .background(.background, in: RoundedRectangle(cornerRadius: 12))
  }
}

struct Board: View {
  let panel: Panel
  func emit(_ action: String, _ object: [String:Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: object),
          let text = String(data: data, encoding: .utf8) else { return }
    print("\(action) \(panel.revision) \(panel.epoch) \(text)")
    fflush(stdout)
  }
  func report(_ size: CGSize, _ content: CGSize) {
    emit("report", ["width":Int(size.width),"height":Int(size.height),
                    "clipped":content.height > size.height || content.width > size.width])
  }
  func choose(_ i: Int) {
    print("select \(panel.revision) \(panel.epoch) \(i)")
    fflush(stdout)
  }
  var body: some View {
    HStack(spacing: 0) {
      VStack(alignment: .leading, spacing: 14) {
        Label("Portal", systemImage: "square.and.pencil").foregroundStyle(.secondary)
        Text(panel.title).font(.title2.bold())
        ScrollView {
          VStack(spacing: 3) {
            ForEach(panel.names.indices, id: \.self) { i in
              Button {
                choose(i)
              } label: {
                Text(verbatim: panel.names[i]).padding(9)
                  .frame(maxWidth: .infinity, alignment: .leading)
                  .background(
                    i == panel.index ? Color.indigo.opacity(0.17) : .clear,
                    in: RoundedRectangle(cornerRadius: 7)
                  )
                  .contentShape(Rectangle())
              }.buttonStyle(.plain)
            }
          }
        }
        Text("Revision \(panel.revision) · \(panel.digest.prefix(8))")
          .font(.caption.monospaced()).foregroundStyle(.secondary)
      }.padding(18).frame(width: 230)
      Divider()
      VStack(alignment: .leading, spacing: 14) {
        HStack {
          Text(verbatim: panel.names[panel.index]).font(.title.bold())
          Spacer()
          Button {
            choose(panel.index - 1)
          } label: {
            Image(systemName: "chevron.left")
          }
          .disabled(panel.index == 0).accessibilityLabel("Previous")
          Button {
            choose(panel.index + 1)
          } label: {
            Image(systemName: "chevron.right")
          }
          .disabled(panel.index + 1 == panel.names.count).accessibilityLabel("Next")
        }
        GeometryReader { viewport in
        ScrollView {
          VStack(spacing: 12) {
            ForEach(panel.blocks.indices, id: \.self) { i in
              Card(send: { emit("input", ["index":i,"input":$0]) }, block: panel.blocks[i])
            }
          }.textSelection(.enabled).background(GeometryReader { content in
            Color.clear.onAppear { report(viewport.size, content.size) }
              .onChange(of: viewport.size) { _, size in report(size, content.size) }
              .onChange(of: content.size) { _, size in report(viewport.size, size) }
          })
        }.id("\(panel.revision)-\(panel.epoch)")
        }
      }.padding(24).background(Color.secondary.opacity(0.045))
    }.frame(minWidth: 740, minHeight: 520)
  }
}

@main
enum PanelEntry {
  @MainActor static func main() throws {
    guard CommandLine.arguments.dropFirst().first == "--snapshot" else {
      let app = NSApplication.shared
      let delegate = PanelHost()
      app.delegate = delegate
      app.setActivationPolicy(.regular)
      withExtendedLifetime(delegate) { app.run() }
      return
    }
    // Exercise the same view hierarchy offline, without opening a window.
    _ = NSApplication.shared
    NSApp.setActivationPolicy(.prohibited)
    while let line = readLine() {
      guard line.utf8.count <= 65536 else { exit(2) }
      let panel = try JSONDecoder().decode(Panel.self, from: Data(line.utf8))
      guard panel.names.indices.contains(panel.index), panel.ids.count == panel.names.count else { exit(2) }
      try autoreleasepool {
        let root = Board(panel: panel).frame(width: 940, height: 700)
          .background(Color(nsColor: .windowBackgroundColor))
        let host = NSHostingView(rootView: root)
        host.frame = CGRect(x: 0, y: 0, width: 940, height: 700)
        host.layoutSubtreeIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { exit(3) }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else { exit(3) }
        if CommandLine.arguments.count == 3 {
          let url = URL(fileURLWithPath: CommandLine.arguments[2])
          try png.write(to: url, options: .withoutOverwriting)
        }
        print("snapshot \(panel.revision) \(panel.index) \(panel.digest) \(png.count)")
        fflush(stdout)
      }
    }
  }
}

@MainActor
final class PanelHost: NSObject, NSApplicationDelegate {
  private var window: NSWindow?
  private var host: NSHostingController<Board>?

  func applicationDidFinishLaunching(_ notification: Notification) {
    DispatchQueue.global().async {
      while let line = readLine() {
        guard line.utf8.count <= 65536,
              let panel = try? JSONDecoder().decode(Panel.self, from: Data(line.utf8)),
              panel.names.indices.contains(panel.index), panel.ids.count == panel.names.count
        else { exit(2) }
        DispatchQueue.main.sync { self.display(panel) }
      }
      DispatchQueue.main.async { NSApp.terminate(nil) }
    }
  }

  private func display(_ panel: Panel) {
    if let host {
      host.rootView = Board(panel: panel)
    } else {
      let controller = NSHostingController(rootView: Board(panel: panel))
      let reader = NSWindow(contentViewController: controller)
      reader.title = "Synth Code · Live panel"
      reader.isReleasedWhenClosed = false
      reader.isRestorable = false
      reader.setContentSize(NSSize(width: 940, height: 700))
      reader.center()
      reader.makeKeyAndOrderFront(nil)
      NSApp.activate(ignoringOtherApps: true)
      host = controller
      window = reader
    }
    print("frame \(panel.revision) \(panel.index) \(panel.digest)")
    fflush(stdout)
  }

  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
    true
  }
}
