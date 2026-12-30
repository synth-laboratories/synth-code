"use strict";

// A formula in words for VoiceOver, and in one line of plain text for a title or a tooltip. Both are
// read from the tree that KaTeX built, so neither parses TeX.
const NotebookMathWords = (() => {
  const LONGEST = 2000;
  const NAMES = {"+":"plus","\u2212":"minus","-":"minus","\u00b1":"plus or minus","\u22c5":"times","\u00d7":"times","*":"star",
    "=":"equals","\u2260":"not equal to","<":"less than",">":"greater than","\u2264":"less than or equal to",
    "\u2265":"greater than or equal to","\u2248":"approximately","\u223c":"distributed as","\u221d":"proportional to",
    "\u2261":"equivalent to","\u2208":"in","\u2209":"not in","\u2282":"subset of","\u2286":"subset of or equal to",
    "\u222a":"union","\u2229":"intersection","\u2205":"empty set","\u2200":"for all","\u2203":"there exists","\u00ac":"not",
    "\u2227":"and","\u2228":"or","\u2192":"to","\u21a6":"maps to","\u21d2":"implies","\u27f9":"implies","\u21d4":"if and only if",
    "\u27fa":"if and only if","\u2211":"sum","\u220f":"product","\u222b":"integral","\u2207":"nabla","\u2202":"partial",
    "\u221e":"infinity","\u2223":"given","|":"bar","\u2225":"norm","\u2032":"prime","\u2026":"dots","\u22ef":"dots","/":"over"};
  const LARGE = new Set(["\u2211","\u220f","\u222b","\u22c3","\u22c2"]);
  const ACCENTS = {"^":["hat","\u0302"],"\u02c6":["hat","\u0302"],"\u02c9":["bar","\u0304"],"\u00af":["bar","\u0304"],"\u203e":["bar","\u0304"],
    "~":["tilde","\u0303"],"\u02dc":["tilde","\u0303"],"\u02d9":["dot","\u0307"],"\u00a8":["double dot","\u0308"],"\u20d7":["vector","\u20d7"]};
  const RAISED = Object.fromEntries([..."0123456789+\u2212=()ni"].map((c, i) => [c, [..."\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079\u207a\u207b\u207c\u207d\u207e\u207f\u2071"][i]]));
  const LOWERED = Object.fromEntries([..."0123456789+\u2212=()aeijnt"].map((c, i) => [c, [..."\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089\u208a\u208b\u208c\u208d\u208e\u2090\u2091\u1d62\u2c7c\u2099\u209c"][i]]));
  const SPACED = /^[=<>+\u2212\u00b1\u00d7\u2260\u2264\u2265\u2248\u223c\u221d\u2261\u2208\u2209\u2282\u2286\u222a\u2229\u2192\u21a6\u21d2\u27f9\u21d4\u27fa\u2223]$/;
  const raw = node => node.text ?? (node.children || []).map(raw).join("");
  const simple = text => [...text].length < 2 || /^\u221a?(?:\d+|\p{L}\p{M}*)[\u00b2\u00b3\u00b9\u2070-\u209c\u1d62\u2c7c]*$/u.test(text);
  const grouped = text => simple(text) ? text : "(" + text + ")";
  const script = (text, letters, mark) => {
    const close = text.replace(/ /g, "");
    return [...close].every(c => letters[c]) ? [...close].map(c => letters[c]).join("") : mark + grouped(text);
  };
  const spoken = {
    leaf: text => " " + (NAMES[text] || text) + " ",
    fraction: (top, bottom) => simple(top) && simple(bottom) ? top + " over " + bottom : "fraction " + top + " over " + bottom + " end fraction",
    choose: (top, bottom) => top + " choose " + bottom,
    power: (base, up) => base + (up === "2" ? " squared" : up === "3" ? " cubed" : /^(?:prime ?)+$/.test(up) ? " " + up :
      simple(up) ? " to the " + up : " to the power " + up + " end power"),
    index: (base, low) => base + " sub " + low + (simple(low) ? "" : " end sub"),
    large: (base, low, up) => base + (low ? up ? " from " + low : " over " + low : "") + (up ? " to " + up : "") + " of ",
    root: (body, order) => (order ? "root " + order : "square root") + " of " + body + (simple(body) ? "" : " end root"),
    accent: (base, mark) => base + " " + (ACCENTS[mark]?.[0] || "with " + (NAMES[mark] || mark) + " above"),
    table: rows => "table, " + rows.map((cells, i) => "row " + (i + 1) + ": " + cells.join(", ")).join("; ") + " end table",
  };
  const plain = {
    leaf: text => SPACED.test(text) ? " " + text + " " : text,
    fraction: (top, bottom) => grouped(top) + "/" + grouped(bottom),
    choose: (top, bottom) => top + " choose " + bottom,
    power: (base, up) => base + (/^\u2032+$/.test(up) ? up : script(up, RAISED, "^")),
    index: (base, low) => base + script(low, LOWERED, "_"),
    large: (base, low, up) => base + (low ? script(low, LOWERED, "_") : "") + (up ? script(up, RAISED, "^") : "") + " ",
    root: (body, order) => (order ? script(order, RAISED, "") : "") + "\u221a" + grouped(body),
    accent: (base, mark) => simple(base) && ACCENTS[mark] ? base + ACCENTS[mark][1] : base,
    table: rows => "[" + rows.map(cells => cells.join(", ")).join("; ") + "]",
  };
  function read(node, form) {
    const parts = node.children || [];
    const all = () => parts.map(child => read(child, form)).join("");
    const part = index => parts[index] ? read(parts[index], form).replace(/\s+/g, " ").trim() : "";
    if (node.text !== undefined) return form.leaf(node.text);
    switch (node.type) {
      case "semantics": return parts[0] ? read(parts[0], form) : "";
      case "annotation": case "mphantom": return "";
      case "mspace": return " ";
      case "mi": case "mn": case "mo": case "mtext": {
        const text = raw(node).replace(/[\u2061-\u2064\u200b]/g, "").replace(/\u00a0/g, " ");
        if (node.type === "mtext") return text;
        return !text ? " " : [...text].length > 1 && /^\p{L}+$/u.test(text) ? " " + text + " " : form.leaf(text);
      }
      case "mfrac": return (node.attributes?.linethickness === "0px" ? form.choose : form.fraction)(part(0), part(1));
      case "msqrt": return form.root(all().trim(), "");
      case "mroot": return form.root(part(0), part(1));
      case "mover": case "munder": case "munderover": case "msub": case "msup": case "msubsup": {
        const base = part(0), bare = raw(parts[0]).replace(/\u2061/g, "");
        const low = /under|sub/.test(node.type) ? part(1) : "";
        const up = /over|sup/.test(node.type) ? part(parts.length - 1) : "";
        if (node.type === "mover" && !LARGE.has(bare)) return form.accent(base, raw(parts[1]));
        if (LARGE.has(bare) || /under/.test(node.type)) return " " + form.large(base, low, up);
        const lowered = low ? form.index(base, low) + (node.type === "munder" ? " " : "") : base;
        return up ? form.power(lowered, up) : lowered;
      }
      case "mtable": return form.table(parts.map(line => (line.children || []).map(cell => read(cell, form).replace(/\s+/g, " ").trim()).filter(Boolean)));
      default: return all();
    }
  }
  const words = form => tree => {
    const text = read(tree, form).replace(/\s+/g, " ").replace(/ ([,;)\]])/g, "$1").replace(/([(\[]) /g, "$1").trim();
    return text.length > LONGEST ? text.slice(0, LONGEST) + "…" : text;
  };
  return {spoken: words(spoken), plain: words(plain)};
})();

// KaTeX builds a MathML DOM in memory. Never execute a project preamble: only literal
// definitions are read from it (macros.js), and KaTeX sees a formula with its macros put in.
const NotebookMath = (() => {
  const LIMITS = {formulas: 4096, source: 8192, cache: 4096, window: 12, message: 256};
  // [open, close, display, KaTeX environment, literal arguments after the opening]
  const environment = (name, display, inner = null, starred = true, args = "") =>
    (starred ? [name, name + "*"] : [name]).map(id =>
      ["\\begin{" + id + "}", "\\end{" + id + "}", display, inner, args]);
  const pairs = [
    ["$$","$$",true], ["\\[","\\]",true], ["\\(","\\)",false],
    ...environment("equation", true),
    ...environment("align", true, "aligned"),
    ...environment("flalign", true, "aligned"),
    ...environment("alignat", true, "alignedat"),
    ...environment("gather", true, "gathered"),
    ...environment("multline", true, "gathered"),
    ...environment("eqnarray", true, "array", true, "{rcl}"),
    ...environment("displaymath", true, null, false),
    ...environment("math", false, null, false),
    ["$","$",false]
  ];
  const escaped = (text,at) => {
    let count=0;
    for (let i=at-1;i>=0 && text[i]==="\\";i--) count++;
    return count%2===1;
  };
  const katexOptions = display => ({
    output: "mathml",
    displayMode: !!display,
    throwOnError: true,
    trust: false,
    strict: "error",
    maxSize: 15,
    maxExpand: 300,
    globalGroup: false,
  });
  const cleanError = err => {
    const raw = String(err?.message || err || "Math syntax error")
      .replace(/^KaTeX parse error:\s*/i, "")
      // KaTeX underlines the place with combining marks and repeats the source after it.
      .replace(/ at (?:position \d+|end of input): [\s\S]*$/, "")
      .replace(/\u0332/g, "")
      .replace(/\s+/g, " ")
      .trim();
    return raw.slice(0, 140) || "Math syntax error";
  };
  const unsupported = message => /^Undefined control sequence|^No such environment|^Unsupported definition/.test(message);
  // Offsets only grow during a scan, so lines are counted once.
  function lineCounter(source) {
    let line = 1, start = 0;
    return offset => {
      for (let nl = source.indexOf("\n", start); nl >= 0 && nl < offset; nl = source.indexOf("\n", start)) {
        line++;
        start = nl + 1;
      }
      return {line, column: offset - start + 1};
    };
  }
  // In prose a dollar can be money, a shell variable or a code span's own text.
  function proseDollar(source, at, right) {
    const inner = source.slice(at + 1, right), after = source[right + 1] || "";
    return !/^\s|\s$|`/.test(inner) && !/[0-9]/.test(after) && !/^[0-9][^\\^_=]*\s[A-Za-z]{2}/.test(inner) &&
      !(/[A-Za-z_]/.test(after) && /^[A-Za-z_]{2}/.test(inner));
  }
  function extractMath(text, maximum=LIMITS.formulas, prose=false) {
    const source = String(text || "");
    const position = lineCounter(source);
    const segments = [];
    const diagnostics = [];
    const defines = prose && NotebookMacros.DEFINES.test(source);
    const unclosed = (at, left, start) => {
      const end = Math.min(source.length, left + 40);
      diagnostics.push({
        ...position(at), at, end,
        snippet: source.slice(at, end).replace(/\s+/g, " ").trim().slice(0, 80),
        message: "Unclosed " + start,
      });
    };
    let at = 0, candidates = 0, fence = -1, coded = 0;
    while (at < source.length && segments.length < maximum && candidates < 2 * LIMITS.formulas) {
      if (!prose && source[at] === "%" && !escaped(source, at)) {
        const nl = source.indexOf("\n", at);
        at = nl < 0 ? source.length : nl + 1;
        continue;
      }
      if (prose && (!at || source[at - 1] === "\n")) {
        const tildes = /^ {0,3}~{3}[^]*?(?:\n {0,3}~{3}~*[ \t]*(?=\n|$)|$)/.exec(source.startsWith("~~~", at) ? source.slice(at) : "");
        if (tildes) { at += tildes[0].length; coded = at; continue; }
        const line = defines ? NotebookMacros.line(source, at) : null;
        if (line) {
          const end = source[line.end - 1] === "\n" ? line.end - 1 : line.end, raw = source.slice(at, end);
          segments.push({at, end, ...position(at), display: false, delimiter: "", raw, formula: raw, tex: raw,
            read: {tex: "", definitions: line.definitions, fault: null, name: ""}});
          at = end;
          continue;
        }
      }
      if (prose && source[at] === "`") {
        const ticks = /^`+/.exec(source.slice(at, at + 16))[0];
        const close = source.indexOf(ticks, at + ticks.length);
        if (close < 0 && ticks.length >= 3) { fence = at; break; } // a fence that is still open holds code only
        at = close < 0 ? at + ticks.length : close + ticks.length;
        if (close >= 0) coded = at;
        continue;
      }
      if (source[at] === "\\" && ["\\", "$", "%"].includes(source[at + 1])) { at += 2; continue; }
      if (!["$", "\\"].includes(source[at])) { at++; continue; }
      const pair = pairs.find(([start]) => source.startsWith(start, at));
      if (!pair) { at++; continue; }
      candidates++;
      const [start, stop, display, inner, args] = pair;
      const left = at + start.length;
      const region = source.slice(left, left + LIMITS.source + stop.length);
      let offset = region.indexOf(stop);
      while (offset >= 0 && escaped(region, offset)) offset = region.indexOf(stop, offset + stop.length);
      if (offset < 0 || offset > LIMITS.source) {
        unclosed(at, left, start);
        at = left;
        continue;
      }
      const right = left + offset;
      const raw = source.slice(left, right);
      if (!raw.trim() || (!display && raw.includes("\n\n"))) {
        if (!display && raw.includes("\n\n")) unclosed(at, left, start);
        at = left;
        continue;
      }
      if (prose && start === "$" && !proseDollar(source, at, right)) { at = left; continue; }
      const end = right + stop.length;
      const formula = inner ? "\\begin{" + inner + "}" + (args || "") + raw + "\\end{" + inner + "}" : raw;
      segments.push({at, end, ...position(at), display, delimiter: start, raw, formula, tex: source.slice(at, end)});
      at = end;
    }
    return {segments, diagnostics, fence, coded};
  }
  function equations(text, maximum=32) {
    return extractMath(text, maximum).segments;
  }
  // Numbering and references belong to the built paper. The preview shows the key.
  function previewable(formula) {
    return formula
      .replace(/\\label\s*\{[^{}]*\}/g, "")
      .replace(/\\(eq)?ref\s*\{([^{}]*)\}/g, (_, paren, key) => {
        const shown = "\\text{" + key.replace(/[\\_^$#&%~]/g, " ") + "}";
        return paren ? "(" + shown + ")" : shown;
      });
  }
  // What the files of a manuscript define.
  const definitions = (...sources) => NotebookMacros.manuscript(sources);
  // SEGMENTS with each formula read: its macros put in, or why not. A macro holds from its definition on.
  function resolved(segments, scope, owner) {
    for (const segment of segments) {
      segment.read ??= NotebookMacros.expand(segment.formula, scope, owner);
      if (segment.read.definitions.length) scope = scope.with(segment.read.definitions, owner);
    }
    return segments;
  }
  const onlyDefines = read => read.definitions.length > 0 && !read.fault && !read.tex.trim();
  // The macros that TEXT defines in its formulas and on lines of their own, outside code.
  const definitionsIn = text => NotebookMacros.DEFINES.test(text) ?
    resolved(extractMath(text, LIMITS.formulas, true).segments, NotebookMacros.NONE).flatMap(({read}) => read.definitions) : [];
  // The parts of TEXT that define macros, as they were written: all that a later text needs of it.
  const definitionText = text => NotebookMacros.DEFINES.test(text) ?
    resolved(extractMath(text, LIMITS.formulas, true).segments, NotebookMacros.NONE)
      .filter(({read}) => read.definitions.length).map(({tex}) => tex).join("\n\n") : "";
  // The project's macros and those of the EARLIER texts of a conversation or page, each with its owner.
  const scopeAfter = earlier => earlier.reduce((scope, [owner, text]) => scope.with(definitionsIn(text), owner), projectMacros);
  const engine = katexApi => katexApi || (typeof katex !== "undefined" ? katex : null);
  // One key press changes one formula. Every other verdict is still good.
  const verdicts = new Map();
  function validateSegment(segment, katexApi, macros = NotebookMacros.NONE) {
    const api = engine(katexApi);
    if (!api) return {ok: false, message: "KaTeX unavailable"};
    const read = NotebookMacros.expand(segment.formula, macros, NotebookMacros.OWNER.shared);
    if (read.fault) return {ok: false, message: NotebookMacros.reason(read)};
    const formula = previewable(read.tex);
    const key = (segment.display ? "D" : "I") + formula;
    if (verdicts.has(key)) return verdicts.get(key);
    let verdict;
    try {
      const options = katexOptions(segment.display);
      if (typeof api.__renderToDomTree === "function") {
        api.__renderToDomTree(formula, options);
      } else if (typeof api.render === "function") {
        api.render(formula, {replaceChildren() {}, appendChild() {}, textContent: ""}, options);
      } else {
        return {ok: false, message: "KaTeX unavailable"};
      }
      verdict = {ok: true, message: ""};
    } catch (err) {
      verdict = {ok: false, message: cleanError(err)};
    }
    if (verdicts.size >= LIMITS.cache) verdicts.clear();
    verdicts.set(key, verdict);
    return verdict;
  }
  function diagnoseMath(text, katexApi, maximum=LIMITS.formulas, macros=definitions(text)) {
    const {segments, diagnostics} = extractMath(text, maximum);
    const allDiagnostics = [...diagnostics];
    for (const seg of segments) {
      const res = validateSegment(seg, katexApi, macros);
      if (!res.ok) {
        allDiagnostics.push({
          line: seg.line,
          column: seg.column,
          at: seg.at,
          end: seg.end,
          snippet: seg.raw.replace(/\s+/g, " ").trim().slice(0, 80),
          message: res.message,
          unsupported: unsupported(res.message),
        });
      }
    }
    allDiagnostics.sort((a, b) => a.line - b.line || a.column - b.column);
    return {segments, diagnostics: allDiagnostics};
  }
  // The macros of the open project's manuscript, for every text outside the manuscript itself.
  let projectMacros = NotebookMacros.NONE;
  function define(sources) {
    const macros = definitions(...sources);
    if (macros.equals(projectMacros)) return false;
    projectMacros = macros;
    return true;
  }
  // A formula, or its source with the reason on hover. Never a blank.
  function expression(h, {formula, display, tex, read}, katexApi, macros = projectMacros) {
    read ??= NotebookMacros.expand(formula, macros, NotebookMacros.OWNER.shared);
    const source = tex || formula, look = display ? "math display" : "math inline";
    const refused = reason => h("span", {class: look + " broken", "data-tex": source, title: reason,
      "aria-label": source + " · " + reason, role: "group"}, h("code", {}, source));
    // What a text defines is neither prose nor a formula: small, and as it was written.
    if (onlyDefines(read)) return h("span", {class: "math-definition small muted", "data-tex": source}, source);
    const api = engine(katexApi);
    if (!api) return refused("KaTeX unavailable");
    if (read.fault) return refused(NotebookMacros.reason(read));
    try {
      const tree = api.__renderToDomTree(previewable(read.tex), katexOptions(display));
      return h("span", {class: look, "data-tex": source, role: "math", "aria-label": NotebookMathWords.spoken(tree)},
        typeof document === "undefined" ? h("span", {class: "math-valid"}, formula) : tree.toNode());
    } catch (err) {
      if (!(err instanceof api.ParseError)) throw err;
      return refused(cleanError(err));
    }
  }
  function counts(report) {
    const absent = report.diagnostics.filter(d => d.unsupported).length;
    return {math: report.segments.length, errors: report.diagnostics.length - absent, absent};
  }
  function summary(report) {
    const {math, errors, absent} = counts(report);
    if (errors) return {text: errors + (errors === 1 ? " math error" : " math errors"), tone: "bad"};
    if (absent) return {text: math + " math · " + absent + " not previewed", tone: "warn"};
    return {text: math ? math + " math" : "", tone: math ? "good" : ""};
  }
  // The formulas around the caret. A long paper has hundreds; the reader edits one.
  function near(segments, caret) {
    if (segments.length <= LIMITS.window) return segments;
    let at = segments.findIndex(item => item.end >= caret);
    if (at < 0) at = segments.length - 1;
    const first = Math.min(Math.max(0, at - 2), segments.length - LIMITS.window);
    return segments.slice(first, first + LIMITS.window);
  }
  function renderPreview(h, status, button, row, text, onJump, katexApi, {report, caret = 0, macros} = {}) {
    macros ??= definitions(text);
    const {segments, diagnostics} = report || diagnoseMath(text, katexApi, LIMITS.formulas, macros);
    if (!segments.length && !diagnostics.length) return [status("No equations")];
    const shown = summary({segments, diagnostics});
    const listed = near(segments, caret);
    const nodes = [
      row(
        status(segments.length + " math"),
        diagnostics.length ? status(shown.text, shown.tone) : status("Valid", "good"),
        listed.length < segments.length ? status("L" + listed[0].line + "–L" + listed.at(-1).line) : null
      ),
    ];
    for (const d of diagnostics.slice(0, LIMITS.window)) {
      nodes.push(row(
        status("L" + d.line + ":" + d.column, d.unsupported ? "warn" : "bad"),
        h("span", {class: "small grow"}, d.message),
        h("code", {class: "small"}, d.snippet),
        button("Jump", () => onJump(d), "quiet")
      ));
    }
    for (const item of listed) {
      const current = item.at <= caret && caret <= item.end;
      nodes.push(row(
        button("L" + item.line + ":" + item.column, () => onJump(item), current ? "quiet selected" : "quiet"),
        expression(h, item, katexApi, macros)
      ));
    }
    return nodes;
  }
  // Notebook text with its formulas drawn. Everything else stays text.
  // A display formula has room of its own, so the empty lines beside it are not drawn.
  // EARLIER holds what was written before it on the same page or in the same conversation.
  function inline(h, text, earlier = []) {
    const nodes = [];
    let offset = 0;
    for (const segment of resolved(extractMath(text, LIMITS.formulas, true).segments, scopeAfter(earlier))) {
      const before = text.slice(offset, segment.at);
      const shown = segment.display ? before.replace(/\s*\n\s*$/, "") : before;
      if (shown) nodes.push(shown);
      nodes.push(expression(h, segment));
      offset = segment.end;
      if (segment.display) offset += /^(?:[ \t]*\n)*/.exec(text.slice(offset))[0].length;
    }
    if (offset < text.length || !nodes.length) nodes.push(text.slice(offset));
    return nodes;
  }
  // One line of a list: every formula stands in the text, and none is cut in the middle.
  function brief(h, text, limit = Infinity) {
    const whole = String(text ?? "");
    const cut = whole.length > limit, marked = /(?:…|\.\.\.)$/.exec(whole);
    let source = cut ? whole : marked ? whole.slice(0, marked.index) : whole;
    const report = extractMath(source, LIMITS.message, true);
    resolved(report.segments, projectMacros);
    let stop = Math.min(limit, source.length);
    if (cut) {
      const across = report.segments.find(item => item.at < stop && item.end > stop);
      if (across) stop = across.at || across.end;
    } else if (marked) {
      const open = openEnd(source, report);
      if (open >= 0) stop = open;
    }
    const nodes = [];
    let offset = 0;
    for (const segment of report.segments.filter(item => item.end <= stop)) {
      if (segment.at > offset) nodes.push(source.slice(offset, segment.at));
      nodes.push(expression(h, {...segment, display: false}));
      offset = segment.end;
    }
    source = source.slice(offset, stop) + (cut || marked ? "…" : "");
    return source || !nodes.length ? [...nodes, source] : nodes;
  }
  // The same for a menu, a name of a control or a drawing, where only plain text can stand.
  function line(text) {
    const source = String(text ?? "");
    if (!/[$\\]/.test(source)) return source;
    let shown = "", offset = 0;
    for (const formula of message(source).formulas) {
      shown += source.slice(offset, formula.at) + formula.plain;
      offset = formula.end;
    }
    return shown + source.slice(offset);
  }
  // What was said in a thread before the request of TURN, or before its ANSWER.
  function saidBefore(turns, turn, answer = false) {
    const {shared, agent} = NotebookMacros.OWNER, at = turns.indexOf(turn);
    const said = turns.slice(0, Math.max(at, 0)).flatMap(one => [[shared, one.instruction ?? ""], [agent, one.answer ?? ""]]);
    return answer ? [...said, [shared, turn.instruction ?? ""]] : said;
  }
  function prose(h,text,earlier) {
    const block=h("div",{class:"math-prose"});
    block.append(...inline(h, String(text ?? ""), earlier));
    return block;
  }
  // Where the end of a reply that is still arriving may yet become a formula, or -1. A price is
  // told from a formula by its second character, so one digit waits for the next.
  const OPEN_DOLLAR = /(?<![\\$])\$(?:(?![\s\d$])[^$\n`]{0,80}|[^$\n`]*[\\^_=][^$\n`]*|\d*)$/;
  const OPEN_NAME = /(?<!\\)\\(?:b(?:e(?:g(?:i(?:n(?:\{[a-z]*\*?)?)?)?)?)?)?$/;
  function openEnd(text, {segments, diagnostics, fence, coded}) {
    const from = segments.at(-1)?.end ?? 0;
    const tail = text.slice(from);
    const starts = diagnostics.filter(d => d.at >= from && d.message !== "Unclosed $" && text.length - d.at <= LIMITS.source)
      .map(d => d.at);
    for (const pattern of fence < 0 ? [OPEN_DOLLAR, OPEN_NAME] : []) {
      const found = pattern.exec(tail);
      if (found) starts.push(from + found.index);
    }
    // A line that may yet define a macro, unless it is code.
    const line = Math.max(...["", " ", "  ", "   "].map(indent => text.startsWith(indent + "\\") ? 0 : -1),
      ...["", " ", "  ", "   "].map(indent => text.lastIndexOf("\n" + indent + "\\") + 1 || -1));
    if (fence < 0 && line >= coded && (line >= from || !segments.at(-1).delimiter) && NotebookMacros.opens(text, line)) starts.push(line);
    return starts.length ? Math.min(...starts) : -1;
  }
  // TeX puts a thin space around `log` and its kind, except before a bracket. KaTeX marks their
  // end with an invisible operator and leaves the space to the browser, which gives none.
  const OPERATOR = "(?:<m(?:sub|sup|subsup|under|over|underover)><mrow>)?<mi[^>]*>[^<]{2,}</mi><mo>\u2061</mo>";
  const BEFORE_OPERATOR = new RegExp("(</m(?:i|n|sub|sup|subsup|frac|sqrt|row)>)(?=" + OPERATOR + ")", "g");
  const AFTER_OPERATOR = /(<mo>\u2061<\/mo>)(?=<m(?:i|n|sub|sup|subsup|frac|sqrt|over)[ >])/g;
  const operatorSpaces = mathml => mathml
    .replace(BEFORE_OPERATOR, '$1<mspace width="0.1667em"></mspace>')
    .replace(AFTER_OPERATOR, '$1<mspace width="0.1667em"></mspace>');
  // The formulas of one message for a view without a page of its own: MathML and its words, or the
  // refusal and the source stays. Formulas after the limit are not listed and stay text.
  const written = new Map();
  // EARLIER holds what was defined before it in its conversation, each text with its owner.
  function message(text, katexApi, earlier = []) {
    const report = extractMath(text, LIMITS.message, true);
    const api = engine(katexApi);
    const asWritten = tex => ({mathml: null, spoken: tex, plain: tex});
    const formulas = resolved(report.segments, scopeAfter(earlier)).map(({at, end, display, tex, read}) => {
      const defines = onlyDefines(read);
      if (defines || read.fault) return {at, end, display, tex, ...asWritten(tex), defines, refusal: defines ? null : NotebookMacros.reason(read)};
      const key = (display ? "D" : "I") + read.tex;
      if (!written.has(key)) {
        let shown;
        try {
          const tree = api.__renderToDomTree(previewable(read.tex), katexOptions(display));
          shown = {mathml: operatorSpaces(tree.toMarkup()), spoken: NotebookMathWords.spoken(tree),
            plain: NotebookMathWords.plain(tree), refusal: null};
        } catch (err) {
          if (!(err instanceof api.ParseError)) throw err;
          shown = {refusal: cleanError(err)};
        }
        if (written.size >= LIMITS.cache) written.clear();
        written.set(key, shown);
      }
      return {at, end, display, tex, defines, ...asWritten(tex), ...written.get(key)};
    });
    return {formulas, open: openEnd(String(text || ""), report)};
  }
  const BLOCKS = /^(?:DIV|P|SECTION|LI|PRE|H[1-6]|TR|DETAILS|SUMMARY)$/;
  // The text of a copied selection, with each formula as the TeX it was written in.
  function copiedText(node) {
    if (node.nodeType === 3) return node.data;
    if (node.dataset?.tex !== undefined) return node.className === "math display" ? "\n" + node.dataset.tex + "\n" : node.dataset.tex;
    if (node.nodeName === "BR") return "\n";
    const text = Array.from(node.childNodes, copiedText).join("");
    return BLOCKS.test(node.nodeName) && text && !text.endsWith("\n") ? text + "\n" : text;
  }
  // The text of what is chosen, with its formulas as they were written. Null when there is none in it.
  function copied(selection) {
    const range = selection.getRangeAt(0).cloneRange();
    const formula = node => (node.nodeType === 1 ? node : node.parentElement)?.closest("[data-tex]");
    // KaTeX's inner text is not TeX, so a partly selected formula is copied whole.
    const first = formula(range.startContainer), last = formula(range.endContainer);
    if (first) range.setStartBefore(first);
    if (last) range.setEndAfter(last);
    const fragment = range.cloneContents();
    return fragment.querySelector("[data-tex]") ? copiedText(fragment).replace(/\n$/, "") : null;
  }
  function metadata(block) {
    if (!block?.metadata) return {};
    try { return typeof block.metadata==="string" ? JSON.parse(block.metadata) || {}:block.metadata; }
    catch { return {}; }
  }
  return {equations,extractMath,definitions,definitionsIn,definitionText,define,diagnoseMath,summary,expression,renderPreview,inline,brief,line,saidBefore,prose,message,copied,copiedText,metadata};
})();

// A blank editor has a page but no selected block. Only an unambiguous claim
// on that page can be inferred. A manual choice lasts until navigation.
const NotebookClaim = {
  location(selection) {
    return {lastPage:selection?.pageID ?? "",lastSelection:selection?.blockID ?? ""};
  },
  resolve(project,selection,state,previous) {
    const {lastPage,lastSelection}=this.location(selection);
    if (state.lastPage===lastPage && state.lastSelection===lastSelection) {
      return previous && project.pages.some(p=>p.blocks?.some(b=>b.id===previous)) ? previous : "";
    }
    state.lastPage=lastPage;
    state.lastSelection=lastSelection;
    const blocks=project.pages.find(p=>p.id===lastPage)?.blocks || [];
    if (lastSelection) return blocks.some(b=>b.id===lastSelection) ? lastSelection : "";
    if (blocks.length===1) return blocks[0].id;
    const questions=blocks.filter(b=>NotebookMath.metadata(b).question);
    return questions.length===1 ? questions[0].id : "";
  }
};

Studio.register("reading",async function render(ui) {
  const {root,selection,project,h,card,button,field,select,row,state,status,refresh,navigate,ask}=ui;
  if (selection?.pageID && state.last!==selection.pageID) {
    state.page=selection.pageID;
    state.last=selection.pageID;
  }
  const page=project.pages.find(p=>p.id===state.page) || project.pages[0];
  if (!page) { root.append(status("No saved pages")); return; }
  const options=project.pages.map(p=>[p.id,p.title]);
  const picker=select(options,page.id,id=>{state.page=id;state.start=0;return refresh();});
  picker.setAttribute("aria-label","Page");
  const body=card(null,h("h2",{class:"title-picker"},picker));
  const first=Math.min(Math.max(0,state.start||0),Math.max(0,page.blocks.length-1));
  const limit=first+50;
  const depth=new Map();
  const pinByBlock=new Map();
  for (const pin of project.evidence || []) {
    if (!pinByBlock.has(pin.block_id)) pinByBlock.set(pin.block_id,new Map());
    pinByBlock.get(pin.block_id).set(pin.evidence_id,pin);
  }
  for (const block of page.blocks.slice(first,limit)) {
    const info=NotebookMath.metadata(block);
    depth.set(block.id,info.parent_id ? (depth.get(info.parent_id)||0)+1:0);
    const item=h("section",{class:"reading-block"+(info.question?" question":"")});
    item.style.marginLeft=Math.min(depth.get(block.id),5)*10+"px";
    item.append(h("div",{class:"math-prose"},...NotebookPageBlocks.draw(ui,block.text,block.parts,block.macros)));
    if (info.view) item.append(await NotebookViews.embed(ui,block.id));
    if (info.widget) item.append(row(button("Open tool",()=>ui.show("widgets",{toolID:block.id}),"quiet")));
    const notes=info.proof_notes;
    if (info.question || notes || info.plot_selection || info.declaration_links?.length) {
      const location=NotebookClaim.location(selection);
      const claim = {claim:block.id,...location,preview:null,request:null};
      const experiment = {blockID:block.id,...location};
      if (info.plot_selection) Object.assign(experiment,{restorePlot:info.plot_selection,reveal:"plot"});
      item.append(row(info.question ? status(!info.question.status || info.question.status==="open" ? "Open question"
        : "Question · "+info.question.status.replaceAll("_"," ")) : null,
        button(info.declaration_links?.length ? "Linked proof":"Proof",()=>ui.show("theory",claim),"quiet"),
        button(info.plot_selection?"Linked plot":"Experiment",()=>ui.show("experiment",experiment),"quiet")));
      if (notes && Object.values(notes).some(value=>typeof value==="string" && value)) {
        const sketch=h("details",{},h("summary",{},"Proof plan"));
        for (const [key,title] of [["scope","Hypotheses"],["quantifiers","Quantifiers"],
          ["definitions","Definitions"],["sketch","Proof sketch"],["obligations","Open obligations"]]) {
          if (typeof notes[key]==="string" && notes[key])
            sketch.append(h("h3",{},title),NotebookMath.prose(h,notes[key]));
        }
        item.append(sketch);
      }
    }
    for (const pin of pinByBlock.get(block.id)?.values() || []) {
      const named=pin.locator && !/^(sha256:)?[0-9a-f]{64}$/.test(pin.locator) ? pin.locator : pin.source_path;
      item.append(row(button("Evidence · "+named,()=>ui.show("evidence",{revision:pin.revision}),"quiet"),
        pin.status==="current" ? null : status(pin.status[0].toUpperCase()+pin.status.slice(1),"warn")));
    }
    item.append(row(button("Open block",()=>navigate(page.id,block.id),"quiet"),
      button("Ask",()=>ask({kind:"block",target_id:block.id,excerpt:block.text}),"quiet")));
    body.append(item);
  }
  if (!ui.active()) return;
  if (first>0) body.append(button("Previous",()=>{state.start=Math.max(0,first-50);return refresh();}));
  if (limit<page.blocks.length) body.append(button("Next",()=>{state.start=limit;return refresh();}));
  root.append(body);
});
