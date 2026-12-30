import Foundation

enum ChautauquaPrismRenderer {
  private static let maxBytes = 262_144
  private static let leanKeywords = Set("theorem|lemma|def|structure|inductive|class|instance|namespace|end|import|open|variable|where|have|let|by|exact|apply|simp|rw|intro|cases|induction|match|with".split(separator: "|"))

  static func render(url: URL, dark: Bool) -> String {
    guard let handle = try? FileHandle(forReadingFrom: url) else {
      return shell(title: url.lastPathComponent, dark: dark, body: "<p class=\"empty\">Unable to read file.</p>")
    }
    defer { try? handle.close() }
    let data: Data
    do { data = try handle.read(upToCount: maxBytes + 1) ?? Data() }
    catch { return emptyHTML(dark: dark, message: "Unable to read file.") }
    let raw = String(decoding: data.prefix(maxBytes), as: UTF8.self), ext = url.pathExtension.lowercased()
    let body = ext == "tex" ? renderTeX(raw) : ext == "lean" ? "<pre class=\"lean\"><code>\(highlightLean(raw))</code></pre>" : renderMarkdown(raw)
    let suffix = data.count > maxBytes ? " · Preview · first 256 KiB" : ""
    return shell(title: url.lastPathComponent + suffix, dark: dark, body: body)
  }

  static func emptyHTML(dark: Bool, message: String) -> String {
    let (bg, muted) = dark ? ("#1d1f21", "#9fa3a8") : ("#ffffff", "#5f6266")
    return "<!doctype html><html><head><meta charset=\"utf-8\"><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\"><style>html,body{margin:0;padding:18px;background:\(bg);color:\(muted);font:12.5px -apple-system,sans-serif}</style></head><body>\(escape(message))</body></html>"
  }

  private static func escape(_ s: String) -> String {
    s.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
      .replacingOccurrences(of: ">", with: "&gt;").replacingOccurrences(of: "\"", with: "&quot;")
  }
  private static func replace(_ s: String, _ pattern: String, _ template: String) -> String {
    guard let re = try? NSRegularExpression(pattern: pattern) else { return s }
    return re.stringByReplacingMatches(in: s, range: NSRange(s.startIndex..<s.endIndex, in: s), withTemplate: template)
  }
  private static func inlineFormat(_ raw: String) -> String {
    var s = replace(escape(raw), #"\$([^$\n]+)\$"#, "<span class=\"math-inline\">$1</span>")
    s = replace(s, #"\\textbf\{([^}]+)\}"#, "<strong>$1</strong>")
    s = replace(s, #"\\(?:textit|emph)\{([^}]+)\}"#, "<em>$1</em>")
    s = replace(s, #"\\texttt\{([^}]+)\}"#, "<code>$1</code>")
    s = replace(s, #"\\(?:cite|ref|eqref)\{([^}]+)\}"#, "<span class=\"cite\">[$1]</span>")
    return replace(replace(s, #"\*\*([^*]+)\*\*"#, "<strong>$1</strong>"), #"`([^`]+)`"#, "<code>$1</code>")
  }
  private static func matchBraced(_ line: String, _ command: String) -> String? {
    let prefix = "\\\(command){"
    guard line.hasPrefix(prefix), let close = line.firstIndex(of: "}") else { return nil }
    let start = line.index(line.startIndex, offsetBy: prefix.count)
    return start <= close ? String(line[start..<close]) : nil
  }
  // Read source tokens once. Styling a generated tag would turn its "class" into Lean.
  private static func highlightLean(_ source: String) -> String {
    var rest = source[...], output = "", plain = rest.startIndex
    func word(_ c: Character) -> Bool { c.isLetter || c.isNumber || c == "_" || c == "'" }
    while let c = rest.first {
      let start = rest.startIndex
      let style: String
      if rest.hasPrefix("/-") {
        var depth = 1
        rest.removeFirst(2)
        while !rest.isEmpty && depth > 0 {
          if rest.hasPrefix("/-") { depth += 1; rest.removeFirst(2) }
          else if rest.hasPrefix("-/") { depth -= 1; rest.removeFirst(2) }
          else { rest.removeFirst() }
        }
        style = "cm"
      } else if rest.hasPrefix("--") {
        rest = rest.drop(while: { !$0.isNewline })
        style = "cm"
      } else if c == "\"" || c == "«" {
        let closer: Character = c == "«" ? "»" : c
        rest.removeFirst()
        while let token = rest.popFirst(), token != closer {
          if c == "\"", token == "\\", !rest.isEmpty { rest.removeFirst() }
        }
        continue
      } else if word(c) {
        rest = rest.drop(while: word)
        let token = source[start..<rest.startIndex]
        if token == "sorry" || token == "axiom" { style = "warn" }
        else if leanKeywords.contains(token) { style = "kw" }
        else { continue }
      } else {
        rest.removeFirst()
        continue
      }
      output += escape(String(source[plain..<start]))
      let token = escape(String(source[start..<rest.startIndex]))
      output += "<span class=\"\(style)\">\(token)</span>"
      plain = rest.startIndex
    }
    return output + escape(String(source[plain...]))
  }

  private static func renderTeX(_ source: String) -> String {
    var out = [String](), buf = [String](), inMath = false, inBody = !source.contains("\\begin{document}")
    for line in source.components(separatedBy: .newlines) {
      let t = line.trimmingCharacters(in: .whitespaces)
      if t.hasPrefix("\\begin{document}") { inBody = true; continue }
      if t.hasPrefix("\\end{document}") { break }
      if let title = matchBraced(t, "title") { out.append("<h1>\(escape(title))</h1>"); continue }
      if !inBody || t.isEmpty || t.hasPrefix("%") { continue }
      let starts = t.hasPrefix("\\[") || t.hasPrefix("$$") || t.hasPrefix("\\begin{equation") || t.hasPrefix("\\begin{align")
      let ends = t.hasSuffix("\\]") || t.hasSuffix("$$") || t.contains("\\end{equation") || t.contains("\\end{align")
      if !inMath && starts {
        let single = (t.hasPrefix("$$") && t.count > 2 && t.hasSuffix("$$")) || (t.hasPrefix("\\[") && t.hasSuffix("\\]")) || t.contains("\\end{equation") || t.contains("\\end{align")
        if single { out.append("<div class=\"math-block\">\(escape(t))</div>") } else { inMath = true; buf = [t] }
      } else if inMath {
        buf.append(t)
        if ends { out.append("<div class=\"math-block\">\(escape(buf.joined(separator: "\n")))</div>"); inMath = false; buf = [] }
      } else if let s = matchBraced(t, "section*") ?? matchBraced(t, "section") { out.append("<h2>\(inlineFormat(s))</h2>") }
      else if let s = matchBraced(t, "subsection*") ?? matchBraced(t, "subsection") { out.append("<h3>\(inlineFormat(s))</h3>") }
      else if let env = matchBraced(t, "begin") { out.append("<div class=\"env\"><span class=\"env-tag\">\(escape(env.capitalized))</span>") }
      else if t.hasPrefix("\\end{") { out.append("</div>") } else { out.append("<p>\(inlineFormat(t))</p>") }
    }
    if inMath { out.append("<div class=\"math-block\">\(escape(buf.joined(separator: "\n")))</div>") }
    return out.isEmpty ? "<p class=\"empty\">Empty document.</p>" : out.joined(separator: "\n")
  }

  private static func renderMarkdown(_ source: String) -> String {
    var out = [String](), inCode = false, inMath = false, lang = "", buf = [String]()
    let headings = [("#### ", "h4"), ("### ", "h3"), ("## ", "h2"), ("# ", "h1")]
    for line in source.components(separatedBy: .newlines) {
      let t = line.trimmingCharacters(in: .whitespaces)
      if !inMath && t.hasPrefix("```") {
        if inCode {
          let code = buf.joined(separator: "\n")
          out.append("<pre><code>\(lang == "lean" ? highlightLean(code) : escape(code))</code></pre>")
          inCode = false; buf = []; lang = ""
        } else { inCode = true; lang = String(t.dropFirst(3)).trimmingCharacters(in: .whitespaces).lowercased() }
        continue
      }
      if inCode { buf.append(line); continue }
      if t.hasPrefix("$$") {
        if !inMath && t.count > 2 && t.hasSuffix("$$") { out.append("<div class=\"math-block\">\(escape(t))</div>") }
        else if inMath { buf.append(t); out.append("<div class=\"math-block\">\(escape(buf.joined(separator: "\n")))</div>"); inMath = false; buf = [] }
        else { inMath = true; buf = [t] }
        continue
      }
      if inMath { buf.append(t); continue }
      if t.isEmpty { continue }
      if let (pfx, tag) = headings.first(where: { t.hasPrefix($0.0) }) { out.append("<\(tag)>\(inlineFormat(String(t.dropFirst(pfx.count))))</\(tag)>") }
      else if t.hasPrefix("> ") { out.append("<blockquote>\(inlineFormat(String(t.dropFirst(2))))</blockquote>") }
      else if t.hasPrefix("- ") || t.hasPrefix("* ") { out.append("<div class=\"li\">&bull; \(inlineFormat(String(t.dropFirst(2))))</div>") }
      else if t == "---" || t == "***" { out.append("<hr>") } else { out.append("<p>\(inlineFormat(t))</p>") }
    }
    if inCode { out.append("<pre><code>\(escape(buf.joined(separator: "\n")))</code></pre>") }
    if inMath { out.append("<div class=\"math-block\">\(escape(buf.joined(separator: "\n")))</div>") }
    return out.isEmpty ? "<p class=\"empty\">Empty document.</p>" : out.joined(separator: "\n")
  }

  private static func shell(title: String, dark: Bool, body: String) -> String {
    let c = dark
      ? "--bg:#1d1f21;--ink:#e3e4e6;--muted:#9fa3a8;--rule:#34373b;--accent:#72d4b7;--code:#26292c"
      : "--bg:#fff;--ink:#1e211f;--muted:#5f6266;--rule:#e7e7e3;--accent:#14604f;--code:#f6f6f4"
    let css = ":root{\(c)}html,body{margin:0;padding:0;background:var(--bg);color:var(--ink);font:13.5px/1.56 \"Iowan Old Style\",\"New York\",Georgia,serif}main{padding:14px 16px 24px;max-width:680px}.doc{font:500 11px -apple-system,sans-serif;color:var(--muted);margin:0 0 10px;border-bottom:1px solid var(--rule);padding-bottom:6px}h1{font-size:1.35em;font-weight:600;line-height:1.2;margin:0 0 10px}h2{font:600 1em -apple-system,sans-serif;margin:16px 0 6px}h3,h4{font:600 .92em -apple-system,sans-serif;margin:12px 0 4px;color:var(--muted)}p,.li{margin:0 0 8px}.li{padding-left:10px}blockquote{margin:8px 0;padding:4px 10px;border-left:2px solid var(--accent);color:var(--muted)}hr{border:0;border-top:1px solid var(--rule);margin:12px 0}.math-inline{font-family:\"STIX Two Math\",\"STIXGeneral\",serif}.math-block{font:12.5px/1.45 \"STIX Two Math\",\"STIXGeneral\",serif;background:var(--code);border:1px solid var(--rule);border-radius:6px;padding:8px 10px;margin:8px 0;white-space:pre-wrap;overflow-x:auto}.env{border-left:2px solid var(--accent);background:var(--code);padding:6px 10px;margin:8px 0;border-radius:0 6px 6px 0}.env-tag{font:600 11px -apple-system,sans-serif;color:var(--accent);display:block;margin-bottom:2px}.cite{font:500 11px -apple-system,sans-serif;color:var(--accent)}code{font:11.5px ui-monospace,\"SF Mono\",Menlo,monospace;background:var(--code);padding:1px 4px;border-radius:4px}pre{background:var(--code);border:1px solid var(--rule);border-radius:6px;padding:10px;overflow-x:auto;margin:8px 0}pre code{background:none;padding:0;line-height:1.45}.kw{color:var(--accent);font-weight:600}.cm{color:var(--muted);font-style:italic}.warn{color:#c05046;font-weight:600}.empty{color:var(--muted);font:12px -apple-system,sans-serif}"
    return "<!doctype html><html><head><meta charset=\"utf-8\"><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\"><style>\(css)</style></head><body><main><div class=\"doc\">\(escape(title))</div>\(body)</main></body></html>"
  }
}
