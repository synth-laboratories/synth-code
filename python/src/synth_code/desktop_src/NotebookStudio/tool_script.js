// An agent's script as a person reads it: every line with its number, what changed, and what went wrong in plain words.
const NotebookToolScript = (() => {
  "use strict";

  // Past this many line pairs a comparison costs more than it tells; the whole middle counts as rewritten.
  const PAIRS_MAX = 4e6, INDENT_MAX = 12;
  // Characters that show nothing, or that turn the direction of the text round, would hide code from its reader.
  const HIDDEN = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]/g;

  const lines = script => script.replace(/\n+$/, "").split("\n");

  // Lines of both scripts in reading order. A line that is gone has no number.
  function changes(before, after) {
    const old = lines(before), now = lines(after);
    let head = 0, tail = 0;
    while (head < old.length && head < now.length && old[head] === now[head]) head += 1;
    while (tail < old.length - head && tail < now.length - head && old[old.length - 1 - tail] === now[now.length - 1 - tail]) tail += 1;
    const a = old.slice(head, old.length - tail), b = now.slice(head, now.length - tail);
    const same = (text, index) => ({ kind: "same", text, number: index + 1 });
    const middle = [];
    if (a.length * b.length > PAIRS_MAX) {
      middle.push(...a.map(text => ({ kind: "minus", text, number: null })), ...b.map((text, index) => ({ kind: "plus", text, number: head + index + 1 })));
    } else {
      const width = b.length + 1, kept = new Uint16Array((a.length + 1) * width);
      for (let i = a.length - 1; i >= 0; i -= 1) for (let j = b.length - 1; j >= 0; j -= 1)
        kept[i * width + j] = a[i] === b[j] ? kept[(i + 1) * width + j + 1] + 1 : Math.max(kept[(i + 1) * width + j], kept[i * width + j + 1]);
      for (let i = 0, j = 0; i < a.length || j < b.length;) {
        if (i < a.length && j < b.length && a[i] === b[j]) { middle.push(same(b[j], head + j)); i += 1; j += 1; }
        else if (i < a.length && (j === b.length || kept[(i + 1) * width + j] >= kept[i * width + j + 1])) { middle.push({ kind: "minus", text: a[i], number: null }); i += 1; }
        else { middle.push({ kind: "plus", text: b[j], number: head + j + 1 }); j += 1; }
      }
    }
    return [...now.slice(0, head).map(same), ...middle,
      ...now.slice(now.length - tail).map((text, index) => same(text, now.length - tail + index))];
  }

  function count(rows) {
    const of = kind => rows.filter(item => item.kind === kind).length;
    return `+${of("plus")} −${of("minus")}`;
  }

  function code(h, text) {
    const parts = [];
    let from = 0;
    for (const found of text.matchAll(HIDDEN)) {
      parts.push(text.slice(from, found.index), h("span", { class: "hidden-character" }, "U+" + found[0].codePointAt(0).toString(16).toUpperCase().padStart(4, "0")));
      from = found.index + found[0].length;
    }
    return [...parts, text.slice(from)];
  }

  // `before` is an earlier script to compare with; `failed` is the line an error names.
  function view(h, script, { before = null, failed = null, label = "Script" } = {}) {
    const rows = before === null ? lines(script).map((text, index) => ({ kind: "same", text, number: index + 1 })) : changes(before, script);
    const signs = { plus: "+", minus: "−", same: "" };
    return h("div", { class: "tool-script" + (before === null ? "" : " compared"), role: "region", "aria-label": label, tabindex: 0 },
      rows.map(({ kind, text, number }) => {
        const line = h("div", { class: "line " + kind + (number !== null && number === failed ? " failed" : ""),
          "data-line": number ?? "", "data-sign": signs[kind] }, code(h, text));
        line.style.setProperty("--deep", Math.min(INDENT_MAX, /^\s*/.exec(text)[0].length));
        return line;
      }));
  }

  const amount = value => value.toLocaleString("en-US");
  const memory = bytes => amount(Math.round(bytes / 1048576)) + " MB";
  const limitWords = limits => `${amount(limits.steps)} steps, ${amount(limits.seconds)} s or ${memory(limits.memory_bytes)}`;

  // The engine's own words name the block, then the fault. The page shows the fault, without an internal id.
  function detailWords(detail) {
    const said = detail.replace(/^[a-z][a-z0-9_]*:[a-z_]+ · /, "").replace(/'([^']*)'/g, "“$1”");
    const unknown = /^attempt to \w+ a nil value(?: \((\w+) “([^”]*)”\))?/.exec(said);
    if (unknown) return unknown[2] ? `“${unknown[2]}” is ${unknown[1] === "global" ? "not available to a tool" : "empty"}` : "A value is empty";
    return said.replace(/ no row [0-9a-f]{16}$/, " no such row");
  }

  function errorWords(error, limits) {
    const known = {
      lua_fuel_exceeded: `Stopped after ${amount(limits.steps)} steps`,
      lua_timeout: `Stopped after ${amount(limits.seconds)} s`,
      lua_memory_exceeded: `Stopped at ${memory(limits.memory_bytes)} of memory`,
      lua_output_limit_exceeded: "Stopped, too much output",
      max_ops_exceeded: "Stopped, too many changes at once",
      max_depth_exceeded: "Stopped, it kept starting itself again",
      lua_interpreter_missing: "This build cannot run scripts",
      lua_host_untrusted: "The script runner is not the one that was shipped",
      lua_sandbox_unavailable: "The system refused the script sandbox",
      lua_key_reserved: `${keyName(error.detail)} is already taken`,
      lua_key_unsupported: `“${error.detail}” cannot be a key`,
      lua_surface_unsupported: `“${error.detail.split(" ")[0]}” is not available to a tool`,
    }[error.code];
    const text = known || detailWords(error.detail);
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  // `alt+r`, the way a Mac writes it.
  const keyName = keys => keys.replace(/^alt\+/, "⌥").toUpperCase();

  return { changes, count, errorWords, keyName, limitWords, lines, view };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookToolScript = NotebookToolScript;
