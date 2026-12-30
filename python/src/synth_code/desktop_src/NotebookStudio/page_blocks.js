// Code, a table or an image in a block. The store says where each part stands (notebook_page_blocks.py); here it is only
// drawn, and always as text: nothing of a note is read as HTML, and an image comes from the project or not at all.
const NotebookPageBlocks = (() => {
  "use strict";

  const FENCE = /^ {0,3}(`{3,}|~{3,})[ \t]*(.*)$/;

  // Whether what is typed at CARET is code. The fences are those of `Fence` in notebook_page_blocks.py.
  function inCode(text, caret) {
    let open = null, at = 0;
    for (const line of text.split("\n")) {
      const end = at + line.length;
      if (open) {
        const body = line.trimEnd(), mark = open[0];
        let start = body.length;
        while (start && body[start - 1] === mark) start -= 1;
        const before = body.slice(0, start);
        if (body.length - start >= open.length && (!before.trim() || (mark === "`" && !before.includes("`")))) {
          if (caret <= at + start) return true;
          open = null;
        }
      } else {
        const match = FENCE.exec(line);
        if (match && !(match[1][0] === "`" && match[2].includes("`"))) {
          if (caret < end) return false;
          open = match[1];
        }
      }
      if (caret <= end) return open !== null;
      at = end + 1;
    }
    return open !== null;
  }

  // Return makes a new line in code and in a table, and a new block in any other text.
  function keepsReturn(text, caret) {
    return inCode(text, caret) || text.slice(text.lastIndexOf("\n", caret - 1) + 1).trimStart().startsWith("|");
  }

  // Tab in code writes spaces. Elsewhere it moves the block.
  function indents(area) {
    if (!inCode(area.value, area.selectionStart)) return false;
    area.setRangeText("    ", area.selectionStart, area.selectionEnd, "end");
    area.dispatchEvent(new Event("input", { bubbles: true }));
    return true;
  }

  const limited = (h, part) => part.limited ? h("span", { class: "small warn" }, part.limited) : null;

  function code(h, text, part) {
    return h("figure", { class: "page-code" },
      part.language || part.limited ? h("figcaption", { class: "row" }, h("span", { class: "small" }, part.language), limited(h, part)) : null,
      h("pre", {}, h("code", {}, text.slice(part.from, part.to))));
  }

  function table(h, text, part, earlier) {
    const row = (cells, tag) => h("tr", {}, ...cells.map(([start, end], column) => {
      const cell = h(tag, {}, ...NotebookMath.inline(h, text.slice(start, end).replaceAll("\\|", "|"), earlier));
      cell.style.textAlign = part.align[column];
      return cell;
    }));
    const [head, ...body] = part.rows;
    return h("div", { class: "page-table" }, h("table", {}, h("thead", {}, row(head, "th")),
      h("tbody", {}, ...body.map(cells => row(cells, "td")))), limited(h, part));
  }

  function image(ui, part) {
    const { h } = ui, name = part.alt || part.path;
    const figure = h("figure", { class: "page-image" }, h("span", { class: "small" }, name));
    const refuse = reason => figure.replaceChildren(h("span", {}, name), h("span", { class: "small warn" }, reason));
    if (part.refusal) { refuse(part.refusal); return figure; }
    void (async () => {
      let shown;
      try { shown = await ui.call("files/image", { path: part.path }); }
      catch { refuse("Image not loaded"); return; }
      if (shown.refusal) { refuse(shown.refusal); return; }
      figure.replaceChildren(h("img", { src: `data:${shown.mime};base64,${shown.base64}`, alt: name,
        width: shown.width, height: shown.height }));
    })();
    return figure;
  }

  const ROAM_TOKEN = /\{\{\[\[(TODO|DONE)\]\]\}\}|\{\{embed:\s*\(\(([^()\n]+)\)\)\s*\}\}|#\[\[([^\]\n]+)\]\]|\[\[([^\]\n]+)\]\]|\(\(([^()\n]+)\)\)|(`[^`\n]+`)|(^|[\s(])(#[A-Za-z0-9][A-Za-z0-9_/-]*)/g;
  const ROAM_QUICK = /[\[\(#`{:]/;
  const ROAM_ATTR = /^([^\s:\[\(#`][^:\n]{0,36})::/;

  function pageTarget(raw) {
    const bar = raw.indexOf("|");
    return bar > 0 ? { label: raw.slice(0, bar), target: raw.slice(0, bar), pageId: raw.slice(bar + 1) } : { label: raw, target: raw, pageId: null };
  }

  function tokenizeString(h, text, opts) {
    if (!text || !ROAM_QUICK.test(text)) return [text];
    const out = [];
    const onPage = opts?.onPageClick || null;
    const onRef = opts?.onBlockRefClick || null;
    let start = 0;
    const attr = ROAM_ATTR.exec(text);
    if (attr) {
      out.push(h("span", { class: "roam-attr" }, attr[0]));
      start = attr[0].length;
    }
    ROAM_TOKEN.lastIndex = start;
    let last = start;
    let m;
    while ((m = ROAM_TOKEN.exec(text)) !== null) {
      if (m.index > last) out.push(text.slice(last, m.index));
      const [whole, task, embedUid, bracketTag, pageRaw, refUid, codeSpan, tagLead, hashTag] = m;
      if (task) {
        out.push(h("span", { class: "roam-task" + (task === "DONE" ? " is-done" : ""), "data-task": task.toLowerCase() }, whole));
      } else if (embedUid || refUid) {
        const uid = (embedUid || refUid).trim();
        out.push(h("span", {
          class: "roam-ref" + (onRef ? " is-clickable" : ""),
          "data-block-ref": uid,
          onclick: onRef ? ev => { ev.stopPropagation(); onRef(uid); } : null,
        }, whole));
      } else if (bracketTag) {
        const info = pageTarget(bracketTag);
        out.push(h("span", {
          class: "roam-tag" + (onPage ? " is-clickable" : ""),
          "data-page-link": info.target,
          onclick: onPage ? ev => { ev.stopPropagation(); onPage(info.target, info.pageId); } : null,
        }, whole));
      } else if (pageRaw) {
        const info = pageTarget(pageRaw);
        out.push(h("span", {
          class: "roam-link" + (onPage ? " is-clickable" : ""),
          "data-page-link": info.target,
          onclick: onPage ? ev => { ev.stopPropagation(); onPage(info.target, info.pageId); } : null,
        },
          h("span", { class: "roam-bracket" }, "[["),
          h("span", { class: "roam-link-label" }, info.label),
          h("span", { class: "roam-bracket" }, "]]")));
      } else if (codeSpan) {
        out.push(h("code", { class: "roam-code" }, codeSpan));
      } else if (hashTag) {
        if (tagLead) out.push(tagLead);
        const tagName = hashTag.slice(1);
        out.push(h("span", {
          class: "roam-tag" + (onPage ? " is-clickable" : ""),
          "data-page-link": tagName,
          onclick: onPage ? ev => { ev.stopPropagation(); onPage(tagName, null); } : null,
        }, hashTag));
      } else {
        out.push(whole);
      }
      last = ROAM_TOKEN.lastIndex;
    }
    if (last < text.length) out.push(text.slice(last));
    return out.length ? out : [text];
  }

  function roamInline(h, nodes, opts) {
    const out = [];
    for (let i = 0; i < nodes.length; i += 1) {
      const item = nodes[i];
      if (typeof item === "string") {
        const parts = tokenizeString(h, item, opts);
        for (let k = 0; k < parts.length; k += 1) out.push(parts[k]);
      } else {
        out.push(item);
      }
    }
    return out;
  }

  // TEXT with its parts drawn. Without parts it is words. MACROS are the earlier lines of the page that define what it uses.
  function draw(ui, text, parts, macros = [], opts = null) {
    const { h } = ui, earlier = macros.map(line => [NotebookMacros.OWNER.agent, line]);
    if (!parts) return roamInline(h, NotebookMath.inline(h, text, earlier), opts);
    return parts.map(part => {
      if (part.kind === "code") return code(h, text, part);
      if (part.kind === "table") return table(h, text, part, earlier);
      if (part.kind === "image") return image(ui, part);
      return h("div", {}, ...roamInline(h, NotebookMath.inline(h, text.slice(part.start, part.end), earlier), opts));
    });
  }

  return { draw, roamInline, inCode, indents, keepsReturn };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookPageBlocks = NotebookPageBlocks;
