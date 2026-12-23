"use strict";

// KaTeX builds a MathML DOM in memory. Never execute a project preamble: only literal
// definitions are read from it, and KaTeX bounds their expansion.
const NotebookMath = (() => {
  const LIMITS = {formulas: 4096, source: 8192, macros: 256, body: 1024, cache: 4096, window: 12, message: 256};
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
  const katexOptions = (display, macros) => ({
    output: "mathml",
    displayMode: !!display,
    throwOnError: true,
    trust: false,
    strict: "error",
    maxSize: 15,
    maxExpand: 300,
    globalGroup: false,
    macros: {...macros},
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
  const unsupported = message => /^Undefined control sequence|^No such environment/.test(message);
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
    const unclosed = (at, left, start) => {
      const end = Math.min(source.length, left + 40);
      diagnostics.push({
        ...position(at), at, end,
        snippet: source.slice(at, end).replace(/\s+/g, " ").trim().slice(0, 80),
        message: "Unclosed " + start,
      });
    };
    let at = 0, candidates = 0, fence = -1;
    while (at < source.length && segments.length < maximum && candidates < 2 * LIMITS.formulas) {
      if (!prose && source[at] === "%" && !escaped(source, at)) {
        const nl = source.indexOf("\n", at);
        at = nl < 0 ? source.length : nl + 1;
        continue;
      }
      if (prose && source[at] === "`") {
        const ticks = /^`+/.exec(source.slice(at, at + 16))[0];
        const close = source.indexOf(ticks, at + ticks.length);
        if (close < 0 && ticks.length >= 3) { fence = at; break; } // a fence that is still open holds code only
        at = close < 0 ? at + ticks.length : close + ticks.length;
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
    return {segments, diagnostics, fence};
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
  function group(source, at) {
    if (source[at] !== "{") return null;
    let depth = 0;
    for (let i = at; i < Math.min(source.length, at + LIMITS.body + 2); i++) {
      if (source[i] === "\\") { i++; continue; }
      if (source[i] === "{") depth++;
      if (source[i] === "}" && --depth === 0) return {body: source.slice(at + 1, i), end: i + 1};
    }
    return null;
  }
  // Literal definitions only. One with a default argument is left out: KaTeX cannot express it.
  function definitions(...sources) {
    const macros = {};
    const found = /\\(?:(?:re)?newcommand|providecommand|DeclareRobustCommand)\*?\s*(?:\{\s*(\\[A-Za-z@]+)\s*\}|(\\[A-Za-z@]+))\s*(?:\[[0-9]\])?\s*(?=\{)|\\(DeclareMathOperator)(\*?)\s*(?:\{\s*(\\[A-Za-z@]+)\s*\}|(\\[A-Za-z@]+))\s*(?=\{)|\\def\s*(\\[A-Za-z@]+)\s*(?:#[1-9]\s*)*(?=\{)/g;
    for (const text of sources) {
      const source = String(text || "").replace(/(^|[^\\])%[^\n]*/g, "$1");
      for (const match of source.matchAll(found)) {
        if (Object.keys(macros).length >= LIMITS.macros) return macros;
        const defined = group(source, match.index + match[0].length);
        if (!defined) continue;
        const [, braced, bare, operator, star, bracedOp, bareOp, primitive] = match;
        macros[braced || bare || bracedOp || bareOp || primitive] = operator ?
          "\\operatorname" + star + "{" + defined.body + "}" : defined.body;
      }
    }
    return macros;
  }
  const engine = katexApi => katexApi || (typeof katex !== "undefined" ? katex : null);
  // One key press changes one formula. Every other verdict is still good.
  const verdicts = new Map();
  function validateSegment(segment, katexApi, macros = {}) {
    const api = engine(katexApi);
    if (!api) return {ok: false, message: "KaTeX unavailable"};
    const formula = previewable(segment.formula);
    const key = JSON.stringify([segment.display, formula, macros]);
    if (verdicts.has(key)) return verdicts.get(key);
    let verdict;
    try {
      const options = katexOptions(segment.display, macros);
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
  // A formula, or its source beside the reason it has no formula. Never a blank.
  function expression(h, {formula, display, tex}, katexApi, macros = {}) {
    const target = h("span", {class: display ? "math display" : "math inline", "data-tex": tex || formula});
    const api = engine(katexApi);
    const source = reason => {
      target.className = (target.className || "math") + " broken";
      target.replaceChildren(h("code", {}, tex || formula), " ", h("span", {class: "small bad"}, reason));
    };
    if (!api) { source("KaTeX unavailable"); return target; }
    try {
      if (typeof api.render === "function" && typeof target.appendChild === "function") {
        api.render(previewable(formula), target, katexOptions(display, macros));
      } else {
        api.__renderToDomTree(previewable(formula), katexOptions(display, macros));
        target.replaceChildren(h("span", {class: "math-valid"}, formula));
      }
    } catch (err) {
      source(cleanError(err));
    }
    return target;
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
  function inline(h, text) {
    const nodes = [];
    let offset = 0;
    for (const segment of extractMath(text, LIMITS.formulas, true).segments) {
      if (segment.at > offset) nodes.push(text.slice(offset, segment.at));
      nodes.push(expression(h, segment));
      offset = segment.end;
    }
    if (offset < text.length || !nodes.length) nodes.push(text.slice(offset));
    return nodes;
  }
  function prose(h,text) {
    const block=h("div",{class:"math-prose"});
    block.append(...inline(h, String(text ?? "")));
    return block;
  }
  // Where the end of a reply that is still arriving may yet become a formula, or -1. A price is
  // told from a formula by its second character, so one digit waits for the next.
  const OPEN_DOLLAR = /(?<![\\$])\$(?:(?![\s\d$])[^$\n`]{0,80}|[^$\n`]*[\\^_=][^$\n`]*|\d*)$/;
  const OPEN_NAME = /(?<!\\)\\(?:b(?:e(?:g(?:i(?:n(?:\{[a-z]*\*?)?)?)?)?)?)?$/;
  function openEnd(text, {segments, diagnostics, fence}) {
    const from = segments.at(-1)?.end ?? 0;
    const tail = text.slice(from);
    const starts = diagnostics.filter(d => d.at >= from && d.message !== "Unclosed $" && text.length - d.at <= LIMITS.source)
      .map(d => d.at);
    for (const pattern of fence < 0 ? [OPEN_DOLLAR, OPEN_NAME] : []) {
      const found = pattern.exec(tail);
      if (found) starts.push(from + found.index);
    }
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
  // The formulas of one message for a view without a page of its own: MathML, or null and the
  // source stays. Formulas after the limit are not listed and stay text.
  const written = new Map();
  function message(text, katexApi) {
    const report = extractMath(text, LIMITS.message, true);
    const api = engine(katexApi);
    const formulas = report.segments.map(({at, end, display, formula, tex}) => {
      const key = (display ? "D" : "I") + formula;
      if (!written.has(key)) {
        let mathml = null;
        try {
          mathml = operatorSpaces(api.renderToString(previewable(formula), katexOptions(display, {})));
        } catch (err) {
          if (!(err instanceof api.ParseError)) throw err;
        }
        if (written.size >= LIMITS.cache) written.clear();
        written.set(key, mathml);
      }
      return {at, end, display, tex, mathml: written.get(key)};
    });
    return {formulas, open: openEnd(String(text || ""), report)};
  }
  const BLOCKS = /^(?:DIV|P|SECTION|LI|PRE|H[1-6]|TR|DETAILS|SUMMARY)$/;
  // The text of a copied selection, with each formula as the TeX it was written in.
  function copiedText(node) {
    if (node.nodeType === 3) return node.data;
    if (node.dataset?.tex !== undefined) return node.dataset.tex;
    if (node.nodeName === "BR") return "\n";
    const text = Array.from(node.childNodes, copiedText).join("");
    return BLOCKS.test(node.nodeName) && text && !text.endsWith("\n") ? text + "\n" : text;
  }
  function onCopy(event) {
    const selection = document.getSelection();
    if (!selection?.rangeCount || selection.isCollapsed || event.target?.closest?.("textarea,input")) return;
    const range = selection.getRangeAt(0).cloneRange();
    const formula = node => (node.nodeType === 1 ? node : node.parentElement)?.closest("[data-tex]");
    // KaTeX's inner text is not TeX, so a partly selected formula is copied whole.
    const first = formula(range.startContainer), last = formula(range.endContainer);
    if (first) range.setStartBefore(first);
    if (last) range.setEndAfter(last);
    const fragment = range.cloneContents();
    if (!fragment.querySelector("[data-tex]") || !event.clipboardData) return;
    event.clipboardData.setData("text/plain", copiedText(fragment).replace(/\n$/, ""));
    event.preventDefault();
  }
  if (typeof document !== "undefined" && document.addEventListener) document.addEventListener("copy", onCopy);
  function metadata(block) {
    if (!block?.metadata) return {};
    try { return typeof block.metadata==="string" ? JSON.parse(block.metadata) || {}:block.metadata; }
    catch { return {}; }
  }
  return {equations,extractMath,definitions,diagnoseMath,summary,expression,renderPreview,inline,prose,message,copiedText,metadata};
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
    item.append(NotebookMath.prose(h,block.text));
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
